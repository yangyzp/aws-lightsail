from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from time import monotonic

import boto3
from sqlalchemy.orm import Session

from app.models import AwsCredit, AwsCredential, User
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


def estimate_monthly_cost(user: User, account_id: str) -> float:
    cache_key = (user.id, account_id)
    cached = _cost_cache.get(cache_key)
    if cached and monotonic() - cached[0] < _COST_CACHE_TTL_SECONDS:
        return cached[1]

    now = datetime.now(timezone.utc)
    total = 0.0
    creds = [c for c in user.credentials if account_key(c) == account_id]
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
            result = _sync_account_rows(db, user, account_id, credential, raw)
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


def monthly_cost_by_account(user: User, account_ids: set[str]) -> dict[str, float]:
    return {account_id: estimate_monthly_cost(user, account_id) for account_id in account_ids}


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
