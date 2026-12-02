from __future__ import annotations

import asyncio
import logging
import re
import time
from threading import Lock

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.database import get_db
from app.deps import get_current_user
from app.models import OperationLog, User
from app.schemas import Ec2InstanceListOut, Ec2InstanceOut, OperationResult
from app.services import ec2, instance_cache
from app.services.traffic import NoCredentialsError, get_user_aws_keys_and_cred

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/ec2", tags=["ec2"])

_INSTANCE_ID_RE = re.compile(r"^i-[0-9a-f]{8,17}$")
_REGION_RE = re.compile(r"^[a-z0-9-]{4,32}$")

# 区域列表按凭证缓存 10 分钟，避免每次进入页面都调用 DescribeRegions
_REGION_CACHE_TTL = 600
_region_cache: dict[int, tuple[float, list[str]]] = {}
_region_cache_lock = Lock()

_op_locks: dict[str, Lock] = {}
_op_locks_guard = Lock()


def _lock_for(user_id: int, credential_id: int, region: str, instance_id: str) -> Lock:
    key = f"{user_id}:{credential_id}:{region}:{instance_id}"
    with _op_locks_guard:
        if key not in _op_locks:
            _op_locks[key] = Lock()
        return _op_locks[key]


def _keys(user: User, credential_id: int | None = None):
    try:
        return get_user_aws_keys_and_cred(user, credential_id)
    except NoCredentialsError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _log(
    db: Session,
    user_id: int,
    action: str,
    region: str | None,
    target: str | None,
    status: str,
    message: str | None = None,
) -> None:
    db.add(
        OperationLog(
            user_id=user_id,
            action=action,
            region=region,
            target=target,
            status=status,
            message=message,
        )
    )


def _regions_for(credential_id: int, access_key_id: str, secret_access_key: str) -> list[str]:
    now = time.monotonic()
    with _region_cache_lock:
        cached = _region_cache.get(credential_id)
    if cached and now - cached[0] < _REGION_CACHE_TTL:
        return cached[1]
    regions = ec2.get_regions(access_key_id, secret_access_key)
    with _region_cache_lock:
        _region_cache[credential_id] = (now, regions)
    return regions


@router.get("/instances", response_model=Ec2InstanceListOut)
async def list_ec2_instances(
    credential_id: int | None = Query(None, description="仅扫描指定凭证；空=全部凭证"),
    refresh: bool = Query(False, description="绕过实例缓存，强制重新扫描 AWS"),
    user: User = Depends(get_current_user),
) -> Ec2InstanceListOut:
    if not user.credentials:
        raise HTTPException(status_code=400, detail="请先绑定 AWS 凭证")

    creds = list(user.credentials)
    if credential_id is not None:
        creds = [c for c in creds if c.id == credential_id]
        if not creds:
            raise HTTPException(status_code=404, detail="凭证不存在")

    sem = asyncio.Semaphore(8)
    collected: list[tuple[int, str | None, dict]] = []
    errors: list[str] = []
    scanned = 0

    async def fetch_for_cred(cred) -> tuple[list[tuple[int, str | None, dict]], list[str], int]:
        if not refresh:
            cached = instance_cache.get("ec2", user.id, cred.id)
            if cached is not None:
                return cached
        try:
            ak, sk, _ = get_user_aws_keys_and_cred(user, cred.id)
            regions = await asyncio.to_thread(_regions_for, cred.id, ak, sk)
        except (NoCredentialsError, RuntimeError, ec2.Ec2Error) as exc:
            msg = getattr(exc, "message", str(exc))
            return [], [f"凭证#{cred.id}: {msg}"], 0
        except Exception as exc:  # noqa: BLE001
            return [], [f"凭证#{cred.id}: {exc}"], 0

        async def fetch_region(region_name: str):
            async with sem:
                try:
                    items = await asyncio.to_thread(
                        ec2.list_instances_in_region, ak, sk, region_name
                    )
                    return region_name, items, None
                except ec2.Ec2Error as exc:
                    return region_name, [], exc
                except Exception as exc:  # noqa: BLE001
                    return region_name, [], ec2.Ec2Error(str(exc))

        outcomes = await asyncio.gather(*(fetch_region(r) for r in regions))
        local_items: list[tuple[int, str | None, dict]] = []
        failures: dict[str, list[str]] = {}
        for region_name, items, failure in outcomes:
            for item in items:
                local_items.append((cred.id, cred.account_label, item))
            if failure is not None:
                message = getattr(failure, "message", str(failure))
                failures.setdefault(message, []).append(region_name)

        local_errors = []
        for message, region_names in failures.items():
            if len(region_names) == 1:
                local_errors.append(f"凭证#{cred.id}/{region_names[0]}: {message}")
            else:
                local_errors.append(f"凭证#{cred.id}/{len(region_names)} 个区域: {message}")
        payload = (local_items, local_errors, len(regions))
        instance_cache.put("ec2", user.id, cred.id, payload, bool(local_errors))
        return payload

    results = await asyncio.gather(*(fetch_for_cred(c) for c in creds))
    for local_items, local_errors, region_count in results:
        collected.extend(local_items)
        errors.extend(local_errors)
        scanned += region_count

    items = [
        Ec2InstanceOut(**raw, credential_id=cred_id, account_label=label)
        for cred_id, label, raw in collected
    ]
    items.sort(key=lambda x: (x.name or x.instance_id).lower())
    return Ec2InstanceListOut(
        items=items,
        errors=errors,
        scanned_regions=scanned,
        credential_count=len(creds),
    )


@router.delete("/instances/{region}/{instance_id}", response_model=OperationResult)
async def terminate_ec2_instance(
    region: str,
    instance_id: str,
    credential_id: int | None = Query(None, description="实例所属凭证；空=默认凭证"),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OperationResult:
    if not _REGION_RE.match(region):
        raise HTTPException(status_code=400, detail="非法的区域名称")
    if not _INSTANCE_ID_RE.match(instance_id):
        raise HTTPException(status_code=400, detail="非法的 EC2 实例 ID")

    ak, sk, cred = _keys(user, credential_id)
    lock = _lock_for(user.id, cred.id, region, instance_id)
    if not lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="该实例正在删除中，请稍后刷新查看")

    try:
        result = await asyncio.to_thread(ec2.terminate_instance, ak, sk, region, instance_id)
        message = result.get("message") or "终止请求已提交"
        _log(db, user.id, "delete_ec2_instance", region, instance_id, "success", message)
        db.commit()
        instance_cache.invalidate_user("ec2", user.id)
        return OperationResult(message=message, region=region, name=instance_id)
    except ec2.Ec2Error as exc:
        _log(db, user.id, "delete_ec2_instance", region, instance_id, "error", exc.message)
        db.commit()
        raise HTTPException(status_code=400, detail=exc.message) from exc
    except Exception as exc:  # noqa: BLE001
        logger.exception("终止 EC2 实例失败")
        _log(db, user.id, "delete_ec2_instance", region, instance_id, "error", str(exc))
        db.commit()
        raise HTTPException(status_code=400, detail=f"删除失败: {exc}") from exc
    finally:
        lock.release()
