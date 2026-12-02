"""实例生命周期片段：让「预计月费用」覆盖月中被删除的实例。"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.models import InstanceLifecycle

logger = logging.getLogger(__name__)


def _naive_utc(value: datetime | None) -> datetime | None:
    """统一存成不带时区的 UTC，与数据库现有 DATETIME 字段保持一致。"""
    if value is None:
        return None
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def track_instance(
    db: Session,
    *,
    user_id: int,
    credential_id: int,
    region: str,
    name: str,
    bundle_id: str | None,
    monthly_price: float | None,
    created_at: datetime | None,
    now: datetime,
) -> InstanceLifecycle:
    """记录一次「看到实例」：没有活跃片段就新建，否则刷新 last_seen/价格。"""
    row = (
        db.query(InstanceLifecycle)
        .filter(
            InstanceLifecycle.user_id == user_id,
            InstanceLifecycle.credential_id == credential_id,
            InstanceLifecycle.region == region,
            InstanceLifecycle.instance_name == name,
            InstanceLifecycle.terminated_at.is_(None),
        )
        .order_by(InstanceLifecycle.id.desc())
        .first()
    )
    seen_at = _naive_utc(now)
    if row is None:
        row = InstanceLifecycle(
            user_id=user_id,
            credential_id=credential_id,
            region=region,
            instance_name=name,
            bundle_id=bundle_id,
            monthly_price=None if monthly_price is None else float(monthly_price),
            first_seen_at=_naive_utc(created_at) or seen_at,
            last_seen_at=seen_at,
        )
        db.add(row)
        return row

    row.last_seen_at = seen_at
    if bundle_id:
        row.bundle_id = bundle_id
    if monthly_price is not None:
        row.monthly_price = float(monthly_price)
    return row


def terminate_instance(
    db: Session,
    *,
    user_id: int,
    credential_id: int,
    region: str,
    name: str,
    now: datetime,
) -> bool:
    """面板主动删除实例时立即结束生命周期，避免等下一次采集才停止计费。"""
    row = (
        db.query(InstanceLifecycle)
        .filter(
            InstanceLifecycle.user_id == user_id,
            InstanceLifecycle.credential_id == credential_id,
            InstanceLifecycle.region == region,
            InstanceLifecycle.instance_name == name,
            InstanceLifecycle.terminated_at.is_(None),
        )
        .order_by(InstanceLifecycle.id.desc())
        .first()
    )
    if row is None:
        return False
    row.terminated_at = _naive_utc(now)
    return True


def close_missing(
    db: Session,
    *,
    user_id: int,
    credential_id: int,
    region: str,
    seen_names: set[str],
    now: datetime,
) -> int:
    """本地区本次没看到的活跃实例视为已删除，终止时间取最后一次看到的时间。"""
    rows = (
        db.query(InstanceLifecycle)
        .filter(
            InstanceLifecycle.user_id == user_id,
            InstanceLifecycle.credential_id == credential_id,
            InstanceLifecycle.region == region,
            InstanceLifecycle.terminated_at.is_(None),
        )
        .all()
    )
    closed = 0
    for row in rows:
        if row.instance_name in seen_names:
            continue
        row.terminated_at = row.last_seen_at or _naive_utc(now)
        closed += 1
    return closed
