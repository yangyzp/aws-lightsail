"""定时流量采集 + 可选超限自动关机。"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from time import monotonic

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import SessionLocal
from app.models import AwsCredential, OperationLog, RegionTrafficSetting, TrafficUsage, User
from app.services import instance_cache, lightsail as ls
from app.services.credits import invalidate_monthly_cost
from app.services.lifecycle import close_missing, track_instance
from app.services.traffic import (
    bytes_to_gb,
    current_year_month,
    effective_auto_stop,
    effective_limit_gb,
    get_credential_keys,
    get_setting,
    invalidate_free_traffic_cache,
    month_start_utc,
    upsert_traffic,
)

logger = logging.getLogger(__name__)

_scheduler: BackgroundScheduler | None = None

# 套餐价格很少变动，按凭证+区域缓存 6 小时，避免每小时为每个区域多打一次 AWS。
_bundle_cache: dict[tuple[int, str], tuple[float, dict[str, float]]] = {}
_BUNDLE_CACHE_TTL_SECONDS = 6 * 60 * 60


def _bundle_prices(
    ak: str, sk: str, credential_id: int, region: str
) -> dict[str, float]:
    cached = _bundle_cache.get((credential_id, region))
    if cached and monotonic() - cached[0] < _BUNDLE_CACHE_TTL_SECONDS:
        return cached[1]
    try:
        prices = {
            b["bundle_id"]: float(b["price"])
            for b in ls.get_bundles(ak, sk, region)
            if b.get("bundle_id") and b.get("price") is not None
        }
    except Exception as exc:  # noqa: BLE001
        logger.warning("获取区域 %s 套餐价格失败: %s", region, exc)
        prices = {}
    _bundle_cache[(credential_id, region)] = (monotonic(), prices)
    return prices


def _sync_credential(db: Session, user: User, cred: AwsCredential) -> int:
    try:
        ak, sk = get_credential_keys(cred)
    except Exception as exc:  # noqa: BLE001
        logger.warning("用户 %s 凭证 #%s 解密失败: %s", user.username, cred.id, exc)
        return 0

    try:
        regions = ls.get_regions(ak, sk)
    except ls.LightsailError as exc:
        logger.warning(
            "用户 %s 凭证 #%s 获取区域失败: %s", user.username, cred.id, exc.message
        )
        return 0

    now = datetime.now(timezone.utc)
    start = month_start_utc(now)
    ym = current_year_month(now)
    count = 0
    instance_changed = False

    for r in regions:
        region = r["name"]
        try:
            instances = ls.list_instances_in_region(ak, sk, region)
        except ls.LightsailError as exc:
            logger.warning(
                "用户 %s 凭证 #%s 区域 %s 列实例失败: %s",
                user.username,
                cred.id,
                region,
                exc.message,
            )
            continue

        prices = _bundle_prices(ak, sk, cred.id, region)
        seen_names: set[str] = set()
        for inst in instances:
            name = inst.get("name")
            if not name:
                continue
            seen_names.add(name)
            track_instance(
                db,
                user_id=user.id,
                credential_id=cred.id,
                region=region,
                name=name,
                bundle_id=inst.get("bundle_id"),
                monthly_price=prices.get(inst.get("bundle_id")),
                created_at=inst.get("created_at"),
                now=now,
            )
            try:
                inn = ls.get_metric_sum_bytes(
                    ak, sk, region, name, "NetworkIn", start, now, 86400
                )
                out = ls.get_metric_sum_bytes(
                    ak, sk, region, name, "NetworkOut", start, now, 86400
                )
                upsert_traffic(db, user.id, cred.id, region, name, ym, inn, out)
                count += 1

                # 可选：超限且勾选了 auto_stop 才关机
                setting = get_setting(db, user.id, region, name, cred.id)
                limit = effective_limit_gb(user, setting)
                auto_stop = effective_auto_stop(user, setting)
                total_gb = bytes_to_gb((inn or 0) + (out or 0))
                state = (inst.get("state") or "").lower()
                if (
                    auto_stop
                    and limit is not None
                    and total_gb > limit
                    and state == "running"
                ):
                    try:
                        ls.stop_instance(ak, sk, region, name)
                        instance_changed = True
                        db.add(
                            OperationLog(
                                user_id=user.id,
                                action="auto_stop_on_limit",
                                region=region,
                                target=name,
                                status="success",
                                message=(
                                    f"超限自动关机: {total_gb}GB > {limit}GB "
                                    f"(credential=#{cred.id})"
                                ),
                            )
                        )
                        logger.warning(
                            "超限自动关机 user=%s %s/%s %.2fGB > %.2fGB",
                            user.username,
                            region,
                            name,
                            total_gb,
                            limit,
                        )
                    except ls.LightsailError as exc:
                        db.add(
                            OperationLog(
                                user_id=user.id,
                                action="auto_stop_on_limit",
                                region=region,
                                target=name,
                                status="error",
                                message=exc.message,
                            )
                        )
                        logger.warning(
                            "超限自动关机失败 user=%s %s/%s: %s",
                            user.username,
                            region,
                            name,
                            exc.message,
                        )
            except ls.LightsailError as exc:
                logger.warning(
                    "采集流量失败 user=%s cred=#%s %s/%s: %s",
                    user.username,
                    cred.id,
                    region,
                    name,
                    exc.message,
                )

        # 本次列实例成功但没再出现的实例视为已删除，记录终止时间供费用估算。
        closed = close_missing(
            db,
            user_id=user.id,
            credential_id=cred.id,
            region=region,
            seen_names=seen_names,
            now=now,
        )
        if closed:
            instance_changed = True
    # 只有状态确实变化（自动关机/外部删除）才清实例缓存；
    # 外部新建实例由「刷新」按钮主动重扫，避免每小时把所有用户的缓存都清掉。
    if instance_changed:
        instance_cache.invalidate_user("lightsail", user.id)
    return count


def _enforce_region_limits(db: Session, user: User) -> None:
    """Stop every running instance in a credential/region when its aggregate limit is exceeded."""
    ym = current_year_month()
    settings = (
        db.query(RegionTrafficSetting)
        .filter(
            RegionTrafficSetting.user_id == user.id,
            RegionTrafficSetting.auto_stop_on_limit.is_(True),
            RegionTrafficSetting.monthly_limit_gb.isnot(None),
        )
        .all()
    )
    if not settings:
        return
    usage_rows = db.query(TrafficUsage).filter(
        TrafficUsage.user_id == user.id, TrafficUsage.year_month == ym
    ).all()
    usage: dict[tuple[int, str], float] = {}
    for row in usage_rows:
        key = (row.credential_id, row.region)
        usage[key] = usage.get(key, 0.0) + bytes_to_gb(
            (row.network_in_bytes or 0) + (row.network_out_bytes or 0)
        )
    credentials = {c.id: c for c in user.credentials}
    for setting in settings:
        key = (setting.credential_id, setting.region)
        total_gb = round(usage.get(key, 0.0), 2)
        limit_gb = float(setting.monthly_limit_gb or 0)
        if limit_gb <= 0 or total_gb <= limit_gb:
            continue
        cred = credentials.get(setting.credential_id)
        if cred is None:
            continue
        try:
            ak, sk = get_credential_keys(cred)
            instances = ls.list_instances_in_region(ak, sk, setting.region)
            for inst in instances:
                if (inst.get("state") or "").lower() != "running" or not inst.get("name"):
                    continue
                try:
                    ls.stop_instance(ak, sk, setting.region, inst["name"])
                    db.add(
                        OperationLog(
                            user_id=user.id,
                            action="auto_stop_region_on_limit",
                            region=setting.region,
                            target=inst["name"],
                            status="success",
                            message=(
                                f"地区总流量超限自动关机: {total_gb}GB > {limit_gb}GB "
                                f"(credential=#{cred.id})"
                            ),
                        )
                    )
                except ls.LightsailError as exc:
                    db.add(
                        OperationLog(
                            user_id=user.id,
                            action="auto_stop_region_on_limit",
                            region=setting.region,
                            target=inst["name"],
                            status="error",
                            message=exc.message,
                        )
                    )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "地区总流量超限自动关机失败 user=%s cred=%s region=%s: %s",
                user.username,
                cred.id,
                setting.region,
                exc,
            )


def sync_user_traffic(db: Session, user: User) -> int:
    """同步用户全部凭证下的实例当月流量。返回成功写入条数。"""
    if not user.credentials:
        return 0
    total = 0
    for cred in list(user.credentials):
        total += _sync_credential(db, user, cred)
    _enforce_region_limits(db, user)
    # 生命周期/实例集合可能变化，清掉预计费用缓存，下次读取按最新片段重算。
    invalidate_monthly_cost(user.id)
    invalidate_free_traffic_cache(user.id)
    db.commit()
    return total


def sync_all_users() -> None:
    db = SessionLocal()
    try:
        # 有任意凭证的用户
        user_ids = [r[0] for r in db.query(AwsCredential.user_id).distinct().all()]
        users = db.query(User).filter(User.id.in_(user_ids)).all() if user_ids else []
        total = 0
        for user in users:
            try:
                # 确保加载 credentials
                _ = list(user.credentials)
                total += sync_user_traffic(db, user)
            except Exception:  # noqa: BLE001
                logger.exception("采集用户 %s 流量异常", user.username)
                db.rollback()
        logger.info("流量采集完成，写入 %s 条记录", total)
    finally:
        db.close()


def start_scheduler() -> BackgroundScheduler:
    global _scheduler
    if _scheduler is not None:
        return _scheduler
    settings = get_settings()
    scheduler = BackgroundScheduler(timezone="UTC")
    scheduler.add_job(
        sync_all_users,
        "interval",
        minutes=max(5, int(settings.collect_interval_minutes or 60)),
        id="traffic_collector",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.start()
    _scheduler = scheduler
    logger.info(
        "流量采集调度已启动，间隔 %s 分钟",
        settings.collect_interval_minutes,
    )
    return scheduler


def stop_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None
