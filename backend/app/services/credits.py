from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from time import monotonic

import boto3
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.models import AwsCredit, AwsCredential, InstanceLifecycle, TrafficUsage, User
from app.services import lightsail as ls
from app.services.traffic import get_credential_keys


# Lightsail 套餐价格一天内基本不变；进程内缓存 24 小时，实例增删时主动失效。
_COST_CACHE_TTL_SECONDS = 24 * 60 * 60
_cost_cache: dict[tuple[int, str], tuple[float, float]] = {}


def invalidate_monthly_cost(user_id: int) -> None:
    """实例创建/删除后调用，避免长时间缓存继续返回旧的预计月费用。"""
    for key in [k for k in _cost_cache if k[0] == user_id]:
        _cost_cache.pop(key, None)


def cached_monthly_cost(user: User, account_id: str) -> float | None:
    cached = _cost_cache.get((user.id, account_id))
    if cached and monotonic() - cached[0] < _COST_CACHE_TTL_SECONDS:
        return cached[1]
    return None


def account_key(cred: AwsCredential) -> str:
    return cred.account_id or f"credential:{cred.id}"


def _month_bounds(now: datetime) -> tuple[datetime, datetime, float]:
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if month_start.month == 12:
        next_month = month_start.replace(year=month_start.year + 1, month=1)
    else:
        next_month = month_start.replace(month=month_start.month + 1)
    return month_start, next_month, (next_month - month_start).total_seconds() / 3600


# Lightsail 流量超额单价（USD/GB）。未列出的区域按 0.09 处理。
_REGION_TRANSFER_RATE: dict[str, float] = {
    "ap-northeast-1": 0.14,  # 东京
    "ap-northeast-2": 0.13,  # 首尔
    "ap-south-1": 0.13,  # 孟买
    "ap-southeast-1": 0.12,  # 新加坡
    "ap-southeast-2": 0.17,  # 悉尼
    "ap-southeast-3": 0.132,  # 雅加达
    "ap-southeast-5": 0.108,  # 马来西亚
    "ap-east-1": 0.09,  # 香港
    "sa-east-1": 0.15,  # 圣保罗
    "eu-south-2": 0.12,  # 西班牙
}
_BUNDLE_TRANSFER_CACHE_TTL_SECONDS = 6 * 60 * 60
_bundle_transfer_cache: dict[tuple[int, str], tuple[float, dict[str, float]]] = {}


def _transfer_rate(region: str) -> float:
    return _REGION_TRANSFER_RATE.get(region, 0.09)


def _bundle_transfer_map(cred: AwsCredential, region: str) -> dict[str, float]:
    """套餐 ID -> 每月流量额度（GB），6 小时进程内缓存。"""
    key = (cred.id, region)
    cached = _bundle_transfer_cache.get(key)
    if cached and monotonic() - cached[0] < _BUNDLE_TRANSFER_CACHE_TTL_SECONDS:
        return cached[1]
    ak, sk = get_credential_keys(cred)
    mapping = {
        b.get("bundle_id"): float(b.get("transfer_per_month_in_gb") or 0.0)
        for b in ls.get_bundles(ak, sk, region)
        if b.get("bundle_id")
    }
    _bundle_transfer_cache[key] = (monotonic(), mapping)
    return mapping


def _overlap_hours(row: InstanceLifecycle, month_start: datetime, next_month: datetime) -> float:
    start = max(_aware_utc(row.first_seen_at), month_start)
    end = min(_aware_utc(row.terminated_at) if row.terminated_at else next_month, next_month)
    return max(0.0, (end - start).total_seconds() / 3600)


def _lifecycle_traffic_overage(
    db: Session,
    user_id: int,
    creds: list[AwsCredential],
    now: datetime,
) -> float:
    """按 账号+区域+套餐 分池，估算本月 Lightsail 流量超额费。

    额度按实例存续小时折算（保守口径，与流量页一致）；超额只对出站流量计费。
    """
    if not creds:
        return 0.0
    month_start, next_month, month_hours = _month_bounds(now)
    cred_ids = [c.id for c in creds]
    segments = (
        db.query(InstanceLifecycle)
        .filter(
            InstanceLifecycle.user_id == user_id,
            InstanceLifecycle.credential_id.in_(cred_ids),
            InstanceLifecycle.first_seen_at < next_month.replace(tzinfo=None),
            or_(
                InstanceLifecycle.terminated_at.is_(None),
                InstanceLifecycle.terminated_at > month_start.replace(tzinfo=None),
            ),
        )
        .all()
    )
    if not segments:
        return 0.0
    usage_rows = (
        db.query(TrafficUsage)
        .filter(
            TrafficUsage.user_id == user_id,
            TrafficUsage.credential_id.in_(cred_ids),
            TrafficUsage.year_month == now.strftime("%Y-%m"),
        )
        .all()
    )
    if not usage_rows:
        return 0.0

    by_cred = {c.id: c for c in creds}
    transfer_maps: dict[tuple[int, str], dict[str, float]] = {}
    failed_regions: set[str] = set()
    allowance: dict[tuple[str, str], float] = defaultdict(float)

    for seg in segments:
        region = seg.region
        if region in failed_regions:
            continue
        key = (seg.credential_id, region)
        if key not in transfer_maps:
            cred = by_cred.get(seg.credential_id)
            if cred is None:
                failed_regions.add(region)
                continue
            try:
                transfer_maps[key] = _bundle_transfer_map(cred, region)
            except Exception:
                # 拿不到套餐额度时不估算该区域，避免把正常流量误判成超额。
                failed_regions.add(region)
                continue
        transfer = transfer_maps[key].get(seg.bundle_id or "")
        if not transfer:
            continue
        allowance[(region, seg.bundle_id)] += (
            transfer * _overlap_hours(seg, month_start, next_month) / month_hours
        )

    segments_by_instance: dict[tuple[int, str, str], list[InstanceLifecycle]] = defaultdict(list)
    for seg in segments:
        segments_by_instance[(seg.credential_id, seg.region, seg.instance_name)].append(seg)

    usage: dict[tuple[str, str], list[float]] = defaultdict(lambda: [0.0, 0.0])
    for row in usage_rows:
        if row.region in failed_regions:
            continue
        candidates = segments_by_instance.get((row.credential_id, row.region, row.instance_name))
        if not candidates:
            continue
        # 同一名字被删后重建时，用量归到本月存续时间最长的片段。
        seg = max(candidates, key=lambda item: _overlap_hours(item, month_start, next_month))
        if not seg.bundle_id:
            continue
        bucket = usage[(row.region, seg.bundle_id)]
        bucket[0] += float(row.network_in_bytes or 0)
        bucket[1] += float(row.network_out_bytes or 0)

    total = 0.0
    for (region, bundle_id), (in_bytes, out_bytes) in usage.items():
        allowed = allowance.get((region, bundle_id), 0.0)
        total_gb = (in_bytes + out_bytes) / (1024 ** 3)
        out_gb = out_bytes / (1024 ** 3)
        excess = max(0.0, total_gb - allowed)
        billable = min(excess, out_gb)
        total += billable * _transfer_rate(region)
    return round(total, 2)


def prorated_month_price(price: float, created_at: datetime | None, now: datetime) -> float:
    """Lightsail 按月价封顶、按小时计费：本月只计创建时刻到月末之间的小时数。"""
    month_start, next_month, month_hours = _month_bounds(now)
    if created_at is None:
        return price
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    start = max(created_at, month_start)
    hours = (next_month - start).total_seconds() / 3600
    if hours <= 0:
        return 0.0
    return price * hours / month_hours


def _aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _lifecycle_month_cost(
    db: Session,
    user_id: int,
    credential_ids: list[int],
    now: datetime,
) -> float | None:
    """按生命周期片段统计本月费用；没有任何片段时返回 None，交由旧逻辑兜底。"""
    month_start, next_month, month_hours = _month_bounds(now)
    rows = (
        db.query(InstanceLifecycle)
        .filter(
            InstanceLifecycle.user_id == user_id,
            InstanceLifecycle.credential_id.in_(credential_ids),
            InstanceLifecycle.first_seen_at < next_month.replace(tzinfo=None),
            or_(
                InstanceLifecycle.terminated_at.is_(None),
                InstanceLifecycle.terminated_at > month_start.replace(tzinfo=None),
            ),
        )
        .all()
    )
    if not rows:
        return None

    total = 0.0
    for row in rows:
        start = max(_aware_utc(row.first_seen_at), month_start)
        # 活跃实例预计到月末；已删除实例只计到终止时刻，删除后的时间不再产生费用。
        end = _aware_utc(row.terminated_at) if row.terminated_at else next_month
        end = min(end, next_month)
        if end <= start:
            continue
        hours = (end - start).total_seconds() / 3600
        total += float(row.monthly_price or 0.0) * hours / month_hours
    return round(total, 2)


def estimate_monthly_cost(
    user: User, account_id: str, db: Session | None = None
) -> float:
    cache_key = (user.id, account_id)
    cached = _cost_cache.get(cache_key)
    if cached and monotonic() - cached[0] < _COST_CACHE_TTL_SECONDS:
        return cached[1]

    now = datetime.now(timezone.utc)
    total = 0.0
    creds = [c for c in user.credentials if account_key(c) == account_id]

    # 优先用采集器记录的生命周期片段：已删除实例在本月产生的费用也能计入。
    if db is not None and creds:
        lifecycle_total = _lifecycle_month_cost(db, user.id, [c.id for c in creds], now)
        if lifecycle_total is not None:
            traffic_total = _lifecycle_traffic_overage(db, user.id, creds, now)
            result = round(lifecycle_total + traffic_total, 2)
            _cost_cache[cache_key] = (monotonic(), result)
            return result

    # 兜底：尚无生命周期数据（刚部署/刚绑定凭证）时扫描当前实例。
    for cred in creds:
        try:
            ak, sk = get_credential_keys(cred)
            regions = ls.get_regions(ak, sk)
        except Exception:
            continue
        for item in regions:
            region = item.get("name")
            if not region:
                continue
            try:
                instances = ls.list_instances_in_region(ak, sk, region)
                if not instances:
                    continue
                prices = {
                    b.get("bundle_id"): b.get("price")
                    for b in ls.get_bundles(ak, sk, region)
                    if b.get("bundle_id")
                }
                for inst in instances:
                    price = prices.get(inst.get("bundle_id"))
                    if price is not None:
                        total += prorated_month_price(
                            float(price), inst.get("created_at"), now
                        )
            except Exception:
                continue
    result = round(total, 2)
    _cost_cache[cache_key] = (monotonic(), result)
    return result


# ---- 与 AWS 实际抵扣券同步（Billing API GetCredits）----

def _amount(value: dict | None) -> float | None:
    if not value:
        return None
    try:
        amount = round(float(value.get("currencyAmount")), 2)
    except (TypeError, ValueError):
        return None
    # AWS 对不适用的金额可能返回 -1 之类的哨兵值，统一按“无数据”处理。
    return amount if amount >= 0 else None


def _timestamp(value) -> datetime | None:
    """把 AWS 返回的时间统一成数据库使用的「不带时区的 UTC 时间」。

    boto3 会把 Timestamp 字段解析成 datetime，因此这里要兼容 datetime、
    纪元秒和 ISO 字符串三种形式。
    """
    if value is None:
        return None
    parsed: datetime | None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, (int, float)):
        try:
            parsed = datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (TypeError, ValueError, OSError):
            return None
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _error_message(exc: Exception) -> str:
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        error = response.get("Error") or {}
        code = error.get("Code") or ""
        message = error.get("Message") or str(exc)
        return f"AWS 错误 [{code}]: {message}" if code else message
    return str(exc)


def _billing_client(ak: str, sk: str):
    return boto3.client(
        "billing",
        region_name="us-east-1",
        aws_access_key_id=ak,
        aws_secret_access_key=sk,
    )


def redeem_credit(ak: str, sk: str, promo_code: str) -> None:
    """调用 billing:RedeemCredits 把促销码兑换到当前 AWS 账号。

    成功时 AWS 返回空响应，新券会进入账号的 credit ledger，随后由 GetCredits 同步。
    """
    client = _billing_client(ak, sk)
    try:
        client.redeem_credits(promoCode=promo_code)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(_error_message(exc)) from exc


def fetch_account_credits(ak: str, sk: str, account_id: str) -> list[dict]:
    """调用 billing:GetCredits 列出账号当前可用/近一年到期的抵扣券。"""
    client = _billing_client(ak, sk)
    now = datetime.now(timezone.utc)
    try:
        response = client.get_credits(
            accountId=account_id,
            startDate=int((now - timedelta(days=364)).timestamp()),
            endDate=int(now.timestamp()),
        )
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(_error_message(exc)) from exc
    return list(response.get("credits") or [])


def fetch_credit_allocations(
    ak: str, sk: str, account_id: str
) -> dict[str, tuple[float, str | None]]:
    """汇总每张券在「已结算账单」里的累计抵扣金额。

    返回 {creditId: (累计抵扣, 最近已结算月份)}。AWS 的 GetCreditAllocationHistory
    会同时返回当月估算（isEstimatedBill=True），这里只累计已出账的月份，
    这样“截至上次结算已用”在月中不会随在途费用跳动。
    """
    client = _billing_client(ak, sk)
    now = datetime.now(timezone.utc)
    params: dict = {
        "accountId": account_id,
        "startDate": int((now - timedelta(days=400)).timestamp()),
        "endDate": int(now.timestamp()),
        "maxResults": 100,
    }
    settled: dict[str, tuple[float, str | None]] = {}
    try:
        while True:
            response = client.get_credit_allocation_history(**params)
            for item in response.get("creditAllocationHistoryList") or []:
                if item.get("isEstimatedBill"):
                    continue
                credit_id = str(item.get("creditId") or "").strip()
                if not credit_id:
                    continue
                amount = item.get("creditAmount") or {}
                try:
                    value = -float(amount.get("currencyAmount"))
                except (TypeError, ValueError):
                    continue
                month = str(item.get("billingMonth") or "")[:7]
                used, through = settled.get(credit_id, (0.0, None))
                used += value
                if month and (through is None or month > through):
                    through = month
                settled[credit_id] = (used, through)
            token = response.get("nextToken")
            if not token:
                break
            params["nextToken"] = token
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(_error_message(exc)) from exc
    return {
        credit_id: (round(used, 2), through) for credit_id, (used, through) in settled.items()
    }


def _resolve_account(cred: AwsCredential, ak: str, sk: str) -> str:
    account = (cred.account_id or "").strip()
    if len(account) == 12 and account.isdigit():
        return account
    account = ls.get_account_id(ak, sk)
    cred.account_id = account
    return account


def _sync_account_rows(
    db: Session,
    user: User,
    account_id: str,
    credential: AwsCredential,
    raw_credits: list[dict],
    allocations: dict[str, tuple[float, str | None]] | None = None,
) -> dict:
    """把 AWS 返回的券写入数据库：优先按 creditId 匹配，其次按名称/金额收养手动记录。"""
    existing = db.query(AwsCredit).filter(AwsCredit.user_id == user.id).all()
    by_aws = {c.aws_credit_id: c for c in existing if c.aws_credit_id}
    manual = [c for c in existing if not c.aws_credit_id]
    stats = {"synced": len(raw_credits), "created": 0, "updated": 0, "adopted": 0}
    now = datetime.now(timezone.utc)

    for item in raw_credits:
        aws_id = str(item.get("creditId") or "").strip()
        if not aws_id:
            continue
        name = (item.get("description") or "").strip()
        initial = _amount(item.get("initialAmount"))
        remaining = _amount(item.get("remainingAmount"))
        estimated = _amount(item.get("estimatedAmount"))
        expires_at = _timestamp(item.get("endDate"))
        products = [str(p) for p in (item.get("applicableProductNames") or [])]

        row = by_aws.get(aws_id)
        if row is None:
            # 早期手动录入时，用户常把名称填进“抵扣券 ID”，因此按名称收养，
            # 避免同步后出现重复记录。仅按总金额匹配容易把不同的券错误合并，
            # 所以这里不采用该策略；名称不一致时会保留手动记录并新增 AWS 记录。
            row = next((m for m in manual if name and m.credit_id.strip() == name), None)
            if row is not None:
                manual.remove(row)
                stats["adopted"] += 1
        if row is None:
            row = AwsCredit(
                user_id=user.id,
                credential_id=credential.id,
                account_id=account_id,
                credit_id=aws_id,
            )
            db.add(row)
            stats["created"] += 1
        else:
            stats["updated"] += 1

        row.aws_credit_id = aws_id
        row.credit_id = aws_id
        if name:
            row.name = name
        row.credential_id = credential.id
        row.account_id = account_id
        if initial is not None:
            row.total_amount = initial
        if remaining is not None:
            row.remaining_amount = remaining
        row.estimated_remaining = estimated
        row.expires_at = expires_at
        row.status = item.get("creditStatus") or None
        row.applicable_products = json.dumps(products, ensure_ascii=False) if products else None
        if allocations is not None:
            if aws_id in allocations:
                settled_used, settled_through = allocations[aws_id]
                row.settled_used = settled_used
                row.settled_through = settled_through
            elif row.settled_used is None:
                # 账单历史只保留有限月份；查不到时不要覆盖已有的结算数据。
                row.settled_used = 0.0
        row.synced_at = now
        row.updated_at = now
        db.add(row)

    db.flush()
    return stats


def sync_user_credits(db: Session, user: User, credential_id: int | None = None) -> dict:
    """按 AWS 账号同步抵扣券余额；一个账号多组凭证时归到默认凭证下。"""
    credentials = [c for c in user.credentials if credential_id is None or c.id == credential_id]
    if not credentials:
        return {"results": [], "errors": [], "synced": 0}

    groups: dict[str, list[AwsCredential]] = {}
    errors: list[dict] = []
    for cred in credentials:
        try:
            ak, sk = get_credential_keys(cred)
            account_id = _resolve_account(cred, ak, sk)
            groups.setdefault(account_id, []).append(cred)
        except Exception as exc:  # noqa: BLE001
            errors.append({"credential_id": cred.id, "error": _error_message(exc)})

    results: list[dict] = []
    for account_id, group in groups.items():
        credential = next((c for c in group if c.is_default), group[0])
        try:
            ak, sk = get_credential_keys(credential)
            raw = fetch_account_credits(ak, sk, account_id)
            try:
                allocations = fetch_credit_allocations(ak, sk, account_id)
            except Exception:  # noqa: BLE001
                # 没有 billing:GetCreditAllocationHistory 权限时保留上次的结算数据，
                # 不影响余额同步。
                allocations = None
            result = _sync_account_rows(
                db, user, account_id, credential, raw, allocations=allocations
            )
            result["credential_id"] = credential.id
            result["account_id"] = account_id
            results.append(result)
        except Exception as exc:  # noqa: BLE001
            errors.append(
                {
                    "credential_id": credential.id,
                    "account_id": account_id,
                    "error": _error_message(exc),
                }
            )

    db.commit()
    return {
        "results": results,
        "errors": errors,
        "synced": sum(int(r.get("synced", 0)) for r in results),
    }


def monthly_cost_by_account(
    user: User, account_ids: set[str], db: Session | None = None
) -> dict[str, float]:
    return {
        account_id: estimate_monthly_cost(user, account_id, db=db)
        for account_id in account_ids
    }


def _order_key(credit: AwsCredit):
    """先到期的抵扣券优先；无到期时间排最后，同到期时间按录入顺序。"""
    expires = credit.expires_at
    # 兼容内存中带时区、数据库读出不带时区两种形式，统一按 UTC 比较。
    if expires is not None and expires.tzinfo is not None:
        expires = expires.astimezone(timezone.utc).replace(tzinfo=None)
    return (expires is None, expires or datetime.max, credit.id)


def monthly_forecast(credits: list[AwsCredit], cost: float) -> dict[int, tuple[float, float]]:
    """按到期时间瀑布式分摊本月预计费用。

    返回 {credit_id: (该券承担的预计月费用, 预计抵扣后余额)}。
    同一账号内先到期的券优先抵扣本月消费；只有前一张余额不足时，
    差额才顺延给下一张。因此后面的券在无需承担费用时，月费用为 0，
    且“预计抵扣后”保持当前剩余金额不变。

    当账号内所有券的当前剩余合计仍不足以覆盖本月费用时，把剩余缺口
    记到第一张仍有余额的券上：这样“预计月费用”显示真实账单金额，
    “预计抵扣后”为负数，提示需要补充抵扣券。
    """
    ordered = sorted(credits, key=_order_key)
    remaining_cost = round(max(0.0, float(cost or 0.0)), 2)
    result: dict[int, tuple[float, float]] = {}
    for credit in ordered:
        remaining = round(max(0.0, float(credit.remaining_amount or 0.0)), 2)
        deduction = round(min(remaining, remaining_cost), 2)
        result[credit.id] = (deduction, round(remaining - deduction, 2))
        remaining_cost = round(max(0.0, remaining_cost - deduction), 2)
    if remaining_cost > 0:
        target = next((c for c in ordered if float(c.remaining_amount or 0.0) > 0), None)
        if target is not None:
            deduction, after = result[target.id]
            result[target.id] = (
                round(deduction + remaining_cost, 2),
                round(after - remaining_cost, 2),
            )
    return result


def forecast_remaining(credits: list[AwsCredit], cost: float) -> dict[int, float]:
    """兼容旧调用：只返回每张券预计抵扣后的余额。"""
    return {credit_id: after for credit_id, (_, after) in monthly_forecast(credits, cost).items()}
