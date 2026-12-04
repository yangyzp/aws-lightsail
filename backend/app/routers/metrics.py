from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from time import monotonic

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.database import get_db
from app.deps import get_current_user
from app.models import RegionTrafficSetting, User
from app.schemas import (
    MetricPoint,
    MetricsSeries,
    RegionTrafficSettingOut,
    RegionTrafficSettingUpdate,
    TrafficSummary,
)
from app.services import instance_cache, lightsail as ls
from app.services.collector import sync_user_traffic
from app.services.traffic import (
    NoCredentialsError,
    build_traffic_summary,
    get_credential_keys,
    get_free_traffic_by_region,
    get_user_aws_keys_and_cred,
    invalidate_free_traffic_cache,
)

router = APIRouter(tags=["metrics"])


def _keys(user: User, credential_id: int | None = None):
    try:
        return get_user_aws_keys_and_cred(user, credential_id)
    except NoCredentialsError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


_LIVE_COUNT_CACHE: dict[tuple[int, str], tuple[float, int | None]] = {}
_LIVE_COUNT_TTL_SECONDS = 30 * 60


async def _live_instance_count(cred, region: str) -> int | None:
    """实例数优先复用实例列表缓存，保证与列表页一致；无缓存时按地区现查并缓存 30 分钟。"""
    cached = instance_cache.get("lightsail", cred.user_id, cred.id)
    if cached is not None:
        items, _errors = cached
        return sum(1 for _cid, _label, raw in items if raw.get("region") == region)
    key = (cred.id, region)
    cached_count = _LIVE_COUNT_CACHE.get(key)
    if cached_count and monotonic() - cached_count[0] < _LIVE_COUNT_TTL_SECONDS:
        return cached_count[1]
    try:
        access_key, secret_key = get_credential_keys(cred)
        instances = await asyncio.to_thread(
            ls.list_instances_in_region, access_key, secret_key, region
        )
        count: int | None = len(instances)
    except Exception:  # noqa: BLE001
        count = None
    _LIVE_COUNT_CACHE[key] = (monotonic(), count)
    return count


def _month_elapsed_ratio(now: datetime | None = None) -> float:
    """本月已过时间占比，至少按 1 天算，避免月初刚过零点把预测放大得离谱。"""
    now = now or datetime.now(timezone.utc)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if month_start.month == 12:
        next_month = month_start.replace(year=month_start.year + 1, month=1)
    else:
        next_month = month_start.replace(month=month_start.month + 1)
    elapsed = max((now - month_start).total_seconds(), 24 * 60 * 60)
    total = (next_month - month_start).total_seconds()
    return min(1.0, elapsed / total)


def _attach_traffic_forecast(rows: list[dict], ratio: float) -> list[dict]:
    """按本月平均速度外推每行，并生成跨账号的同区域汇总。"""
    for row in rows:
        projected_used = round(float(row.get("total_gb") or 0) / ratio, 2)
        row["projected_used_gb"] = projected_used
        row["projected_remaining_gb"] = round(
            float(row.get("projected_free_gb") or 0) - projected_used, 2
        )

    aggregated: dict[str, dict] = {}
    for row in rows:
        item = aggregated.setdefault(
            row["region"],
            {
                "region": row["region"],
                "account_count": 0,
                "instance_count": 0,
                "live_instance_count": None,
                "projected_free_gb": 0.0,
                "total_gb": 0.0,
            },
        )
        item["account_count"] += 1
        item["instance_count"] += int(row.get("instance_count") or 0)
        if row.get("live_instance_count") is not None:
            item["live_instance_count"] = (
                item["live_instance_count"] or 0
            ) + int(row["live_instance_count"])
        item["projected_free_gb"] += float(row.get("projected_free_gb") or 0)
        item["total_gb"] += float(row.get("total_gb") or 0)

    forecast = []
    for item in aggregated.values():
        item["projected_free_gb"] = round(item["projected_free_gb"], 2)
        item["total_gb"] = round(item["total_gb"], 2)
        item["projected_used_gb"] = round(item["total_gb"] / ratio, 2)
        item["projected_remaining_gb"] = round(
            item["projected_free_gb"] - item["projected_used_gb"], 2
        )
        forecast.append(item)
    forecast.sort(key=lambda x: x["region"])
    return forecast


@router.get("/traffic/summary", response_model=TrafficSummary)
async def traffic_summary(
    credential_id: int | None = Query(None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> TrafficSummary:
    data = build_traffic_summary(db, user, credential_id)
    credentials = list(user.credentials)
    free_by_region = await asyncio.to_thread(
        get_free_traffic_by_region, user, credential_id, None, credentials
    )
    regions = {
        (row.get("credential_id"), row["region"]): row for row in data["by_region"]
    }
    labels = {c.id: c.account_label for c in credentials}
    for (credential_id_key, region), quota in free_by_region.items():
        key = (credential_id_key, region)
        row = regions.get(key)
        if row is None:
            row = {
                "region": region,
                "credential_id": credential_id_key,
                "account_label": labels.get(credential_id_key),
                "total_gb": 0.0,
                "instance_count": 0,
            }
            data["by_region"].append(row)
            regions[key] = row
        row["free_gb"] = quota["free_gb"]
        row["projected_free_gb"] = quota["projected_free_gb"]
    for row in data["by_region"]:
        row.setdefault("free_gb", 0.0)
        row.setdefault("projected_free_gb", 0.0)
    cred_by_id = {c.id: c for c in credentials}
    targets = [
        (row, cred_by_id[row["credential_id"]])
        for row in data["by_region"]
        if row.get("credential_id") in cred_by_id
    ]
    if targets:
        counts = await asyncio.gather(
            *(_live_instance_count(cred, row["region"]) for row, cred in targets)
        )
        for (row, _cred), count in zip(targets, counts):
            row["live_instance_count"] = count
    data["by_region"].sort(key=lambda x: x["region"])
    data["free_gb"] = round(sum(q["free_gb"] for q in free_by_region.values()), 2)
    data["projected_free_gb"] = round(
        sum(q["projected_free_gb"] for q in free_by_region.values()), 2
    )
    data["region_forecast"] = _attach_traffic_forecast(
        data["by_region"], _month_elapsed_ratio()
    )
    return TrafficSummary(**data)


@router.get("/traffic/region-settings", response_model=list[RegionTrafficSettingOut])
def list_region_settings(
    credential_id: int | None = Query(None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[RegionTrafficSettingOut]:
    q = db.query(RegionTrafficSetting).filter(RegionTrafficSetting.user_id == user.id)
    if credential_id is not None:
        q = q.filter(RegionTrafficSetting.credential_id == credential_id)
    labels = {c.id: c.account_label for c in user.credentials}
    return [
        RegionTrafficSettingOut(
            region=s.region,
            credential_id=s.credential_id,
            account_label=labels.get(s.credential_id),
            monthly_limit_gb=s.monthly_limit_gb,
            auto_stop_on_limit=bool(s.auto_stop_on_limit),
            note=s.note,
        )
        for s in q.order_by(RegionTrafficSetting.region.asc()).all()
    ]


@router.patch("/traffic/region-settings/{region}", response_model=RegionTrafficSettingOut)
def update_region_setting(
    region: str,
    body: RegionTrafficSettingUpdate,
    credential_id: int = Query(...),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RegionTrafficSettingOut:
    cred = next((c for c in user.credentials if c.id == credential_id), None)
    if cred is None:
        raise HTTPException(status_code=404, detail="凭证不存在")
    setting = (
        db.query(RegionTrafficSetting)
        .filter(
            RegionTrafficSetting.user_id == user.id,
            RegionTrafficSetting.credential_id == credential_id,
            RegionTrafficSetting.region == region,
        )
        .first()
    )
    if setting is None:
        setting = RegionTrafficSetting(
            user_id=user.id, credential_id=credential_id, region=region
        )
    setting.monthly_limit_gb = body.monthly_limit_gb
    setting.auto_stop_on_limit = bool(body.auto_stop_on_limit)
    setting.note = body.note
    db.add(setting)
    db.commit()
    return RegionTrafficSettingOut(
        region=region,
        credential_id=credential_id,
        account_label=cred.account_label,
        monthly_limit_gb=setting.monthly_limit_gb,
        auto_stop_on_limit=setting.auto_stop_on_limit,
        note=setting.note,
    )


@router.post("/traffic/sync")
async def traffic_sync(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    try:
        count = await asyncio.to_thread(sync_user_traffic, db, user)
        invalidate_free_traffic_cache(user.id)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(exc))
    return {"message": f"同步完成，更新 {count} 条记录", "count": count}


@router.get("/metrics/{region}/{name}", response_model=MetricsSeries)
async def metrics(
    region: str,
    name: str,
    period: str = Query("day", pattern="^(day|week|month)$"),
    credential_id: int | None = Query(None),
    user: User = Depends(get_current_user),
) -> MetricsSeries:
    ak, sk, _cred = _keys(user, credential_id)
    now = datetime.now(timezone.utc)
    if period == "day":
        start = now - timedelta(hours=24)
        p = 3600
    elif period == "week":
        start = now - timedelta(days=7)
        p = 3600 * 6
    else:
        start = now - timedelta(days=30)
        p = 86400
    try:
        points = await asyncio.to_thread(
            ls.get_metric_series, ak, sk, region, name, start, now, p
        )
    except ls.LightsailError as exc:
        raise HTTPException(status_code=400, detail=exc.message)
    return MetricsSeries(
        region=region,
        name=name,
        period=period,
        points=[MetricPoint(**pt) for pt in points],
    )
