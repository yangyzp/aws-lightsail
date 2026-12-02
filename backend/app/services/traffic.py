from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from threading import Lock

from sqlalchemy.orm import Session

from app.models import AwsCredential, InstanceSetting, TrafficUsage, User
from app.security import decrypt_secret
from app.services import lightsail as ls

_FREE_CACHE_TTL_SECONDS = 3600
_free_cache: dict[tuple[int, int | None], tuple[datetime, dict[tuple[int, str], dict[str, float]]]] = {}
_free_cache_lock = Lock()


class NoCredentialsError(Exception):
    pass


def get_credential(user: User, credential_id: int | None = None) -> AwsCredential:
    if not user.credentials:
        raise NoCredentialsError("请先绑定 AWS 凭证")
    if credential_id is not None:
        for c in user.credentials:
            if c.id == credential_id:
                return c
        raise NoCredentialsError(f"凭证不存在: {credential_id}")
    cred = user.default_credential
    if not cred:
        raise NoCredentialsError("请先绑定 AWS 凭证")
    return cred


def get_credential_keys(cred: AwsCredential) -> tuple[str, str]:
    ak = decrypt_secret(cred.access_key_id_enc)
    sk = decrypt_secret(cred.secret_access_key_enc)
    return ak, sk


def get_user_aws_keys(user: User, credential_id: int | None = None) -> tuple[str, str]:
    """返回 (access_key, secret_key)。兼容旧调用；多 Key 时默认用 is_default。"""
    cred = get_credential(user, credential_id)
    return get_credential_keys(cred)


def get_user_aws_keys_and_cred(
    user: User, credential_id: int | None = None
) -> tuple[str, str, AwsCredential]:
    cred = get_credential(user, credential_id)
    ak, sk = get_credential_keys(cred)
    return ak, sk, cred


def bytes_to_gb(value: int | float) -> float:
    return round(float(value) / (1024 ** 3), 2)


def current_year_month(now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    return now.strftime("%Y-%m")


def month_start_utc(now: datetime | None = None) -> datetime:
    now = now or datetime.now(timezone.utc)
    return datetime(now.year, now.month, 1, tzinfo=timezone.utc)


def prorated_transfer_gb(
    monthly_gb: float | int | None,
    created_at: datetime | None,
    now: datetime | None = None,
) -> float:
    """Calculate the current month's accrued Lightsail transfer allowance."""
    if monthly_gb is None:
        return 0.0
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    month_start = month_start_utc(now)
    start = month_start
    if created_at is not None:
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        start = max(month_start, created_at)
    if start >= now:
        return 0.0
    next_month = (month_start + timedelta(days=32)).replace(day=1)
    month_hours = (next_month - month_start).total_seconds() / 3600
    elapsed_hours = (now - start).total_seconds() / 3600
    return round(float(monthly_gb) * min(1.0, elapsed_hours / month_hours), 2)


def get_free_traffic_by_region(
    user: User,
    credential_id: int | None = None,
    now: datetime | None = None,
    credentials: list[AwsCredential] | None = None,
    force_refresh: bool = False,
) -> dict[tuple[int, str], dict[str, float]]:
    """Fetch live bundle allowances and aggregate current/projected quota by region."""
    cache_key = (user.id, credential_id)
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    if not force_refresh:
        with _free_cache_lock:
            cached = _free_cache.get(cache_key)
        if cached and (now - cached[0]).total_seconds() < _FREE_CACHE_TTL_SECONDS:
            return cached[1]
    result = _fetch_free_traffic_by_region(user, credential_id, now, credentials)
    with _free_cache_lock:
        _free_cache[cache_key] = (now, result)
    return result


def invalidate_free_traffic_cache(user_id: int | None = None) -> None:
    with _free_cache_lock:
        if user_id is None:
            _free_cache.clear()
        else:
            for key in [key for key in _free_cache if key[0] == user_id]:
                _free_cache.pop(key, None)


def _fetch_free_traffic_by_region(
    user: User,
    credential_id: int | None,
    now: datetime,
    credentials: list[AwsCredential] | None,
) -> dict[tuple[int, str], dict[str, float]]:
    creds = credentials if credentials is not None else list(user.credentials)
    if credential_id is not None:
        creds = [c for c in creds if c.id == credential_id]
    totals: dict[tuple[int, str], dict[str, float]] = {}
    now = now or datetime.now(timezone.utc)
    month_end = (month_start_utc(now) + timedelta(days=32)).replace(day=1)
    month_last_moment = month_end - timedelta(microseconds=1)
    for cred in creds:
        try:
            ak, sk = get_credential_keys(cred)
            regions = ls.get_regions(ak, sk)
        except Exception:
            continue
        def fetch_region(region_item: dict):
            region = region_item.get("name")
            if not region:
                return None
            try:
                instances = ls.list_instances_in_region(ak, sk, region)
                if not instances:
                    return None
                bundles = ls.get_bundles(ak, sk, region)
                transfer_by_bundle = {
                    b.get("bundle_id"): b.get("transfer_per_month_in_gb")
                    for b in bundles
                    if b.get("bundle_id")
                }
                quota = sum(
                    prorated_transfer_gb(
                        transfer_by_bundle.get(inst.get("bundle_id")),
                        inst.get("created_at"),
                        now,
                    )
                    for inst in instances
                )
                projected = sum(
                    prorated_transfer_gb(
                        transfer_by_bundle.get(inst.get("bundle_id")),
                        inst.get("created_at"),
                        month_last_moment,
                    )
                    for inst in instances
                )
                return region, quota, projected
            except Exception:
                return None
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(fetch_region, item) for item in regions]
            for future in as_completed(futures):
                result = future.result()
                if not result:
                    continue
                region, quota, projected = result
                if quota or projected:
                    bucket = totals.setdefault(
                        (cred.id, region), {"free_gb": 0.0, "projected_free_gb": 0.0}
                    )
                    bucket["free_gb"] = round(bucket["free_gb"] + quota, 2)
                    bucket["projected_free_gb"] = round(
                        bucket["projected_free_gb"] + projected, 2
                    )
    return totals


def effective_limit_gb(user: User, setting: InstanceSetting | None) -> float | None:
    if setting is not None and setting.monthly_limit_gb is not None:
        return setting.monthly_limit_gb
    return user.monthly_limit_gb


def effective_auto_stop(user: User, setting: InstanceSetting | None) -> bool:
    if setting is not None:
        return bool(setting.auto_stop_on_limit)
    return bool(user.auto_stop_on_limit_default)


def get_setting(
    db: Session,
    user_id: int,
    region: str,
    instance_name: str,
    credential_id: int | None = None,
) -> InstanceSetting | None:
    q = db.query(InstanceSetting).filter(
        InstanceSetting.user_id == user_id,
        InstanceSetting.region == region,
        InstanceSetting.instance_name == instance_name,
    )
    if credential_id is not None:
        q = q.filter(InstanceSetting.credential_id == credential_id)
    return q.first()


def upsert_traffic(
    db: Session,
    user_id: int,
    credential_id: int,
    region: str,
    instance_name: str,
    year_month: str,
    network_in_bytes: int,
    network_out_bytes: int,
) -> TrafficUsage:
    row = (
        db.query(TrafficUsage)
        .filter(
            TrafficUsage.user_id == user_id,
            TrafficUsage.credential_id == credential_id,
            TrafficUsage.region == region,
            TrafficUsage.instance_name == instance_name,
            TrafficUsage.year_month == year_month,
        )
        .first()
    )
    now = datetime.now(timezone.utc)
    if row is None:
        row = TrafficUsage(
            user_id=user_id,
            credential_id=credential_id,
            region=region,
            instance_name=instance_name,
            year_month=year_month,
            network_in_bytes=network_in_bytes,
            network_out_bytes=network_out_bytes,
            last_synced_at=now,
        )
        db.add(row)
    else:
        # 全量覆盖，禁止增量累加
        row.network_in_bytes = network_in_bytes
        row.network_out_bytes = network_out_bytes
        row.last_synced_at = now
        db.add(row)
    return row


def build_traffic_summary(
    db: Session, user: User, credential_id: int | None = None
) -> dict:
    ym = current_year_month()
    q = db.query(TrafficUsage).filter(
        TrafficUsage.user_id == user.id, TrafficUsage.year_month == ym
    )
    if credential_id is not None:
        q = q.filter(TrafficUsage.credential_id == credential_id)
    rows = q.all()

    settings = db.query(InstanceSetting).filter(InstanceSetting.user_id == user.id).all()
    setting_map = {
        (s.credential_id, s.region, s.instance_name): s for s in settings
    }
    cred_label = {c.id: c.account_label for c in user.credentials}

    instances = []
    region_totals: dict[tuple[int, str], dict] = {}

    for r in rows:
        setting = setting_map.get((r.credential_id, r.region, r.instance_name))
        limit = effective_limit_gb(user, setting)
        auto_stop = effective_auto_stop(user, setting)
        total_bytes = (r.network_in_bytes or 0) + (r.network_out_bytes or 0)
        total_gb = bytes_to_gb(total_bytes)
        over = limit is not None and total_gb > limit
        instances.append(
            {
                "region": r.region,
                "name": r.instance_name,
                "credential_id": r.credential_id,
                "account_label": cred_label.get(r.credential_id),
                "in_gb": bytes_to_gb(r.network_in_bytes or 0),
                "out_gb": bytes_to_gb(r.network_out_bytes or 0),
                "total_gb": total_gb,
                "limit_gb": limit,
                "over_limit": over,
                "auto_stop_on_limit": auto_stop,
                "year_month": ym,
            }
        )
        key = (r.credential_id, r.region)
        bucket = region_totals.setdefault(
            key,
            {
                "region": r.region,
                "credential_id": r.credential_id,
                "account_label": cred_label.get(r.credential_id),
                "total_gb": 0.0,
                "instance_count": 0,
            },
        )
        bucket["total_gb"] = round(bucket["total_gb"] + total_gb, 2)
        bucket["instance_count"] += 1

    by_region = sorted(
        region_totals.values(), key=lambda x: (x["region"], x.get("credential_id") or 0)
    )
    instances.sort(key=lambda x: (x["region"], x["name"], x.get("credential_id") or 0))
    return {
        "year_month": ym,
        "instances": instances,
        "by_region": by_region,
        "free_gb": 0.0,
        "projected_free_gb": 0.0,
        "note": "流量基于 Lightsail NetworkIn/NetworkOut 指标估算；免费额度按套餐、实例创建时间按 UTC 小时比例累积，与账单可能存在差异",
    }


def traffic_for_instance(
    db: Session,
    user: User,
    region: str,
    name: str,
    credential_id: int | None = None,
) -> dict | None:
    ym = current_year_month()
    q = db.query(TrafficUsage).filter(
        TrafficUsage.user_id == user.id,
        TrafficUsage.region == region,
        TrafficUsage.instance_name == name,
        TrafficUsage.year_month == ym,
    )
    if credential_id is not None:
        q = q.filter(TrafficUsage.credential_id == credential_id)
    row = q.first()
    setting = get_setting(db, user.id, region, name, credential_id)
    limit = effective_limit_gb(user, setting)
    if row is None:
        return {
            "in_gb": 0.0,
            "out_gb": 0.0,
            "total_gb": 0.0,
            "limit_gb": limit,
            "over_limit": False,
            "year_month": ym,
        }
    total = (row.network_in_bytes or 0) + (row.network_out_bytes or 0)
    total_gb = bytes_to_gb(total)
    return {
        "in_gb": bytes_to_gb(row.network_in_bytes or 0),
        "out_gb": bytes_to_gb(row.network_out_bytes or 0),
        "total_gb": total_gb,
        "limit_gb": limit,
        "over_limit": limit is not None and total_gb > limit,
        "year_month": ym,
    }
