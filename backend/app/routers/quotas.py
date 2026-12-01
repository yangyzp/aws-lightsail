from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.database import get_db
from app.deps import get_current_user
from app.models import OperationLog, User
from app.schemas import (
    LightsailQuotaListOut,
    LightsailQuotaRequestIn,
    LightsailQuotaRequestListOut,
    LightsailQuotaRequestOut,
)
from app.services.quotas import (
    QuotaError,
    fetch_instance_quota,
    list_lightsail_quotas,
    list_quota_requests,
    request_quota_increase,
)
from app.services.traffic import get_user_aws_keys_and_cred

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/lightsail", tags=["lightsail"])


@router.get("/quotas", response_model=LightsailQuotaListOut)
async def get_lightsail_quotas(
    credential_id: int | None = Query(None),
    regions: str | None = Query(
        None, description="逗号分隔的区域列表，只查询这些区域；空=全部区域"
    ),
    refresh: bool = Query(False, description="忽略 30 天缓存，重新查询 AWS Service Quotas"),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> LightsailQuotaListOut:
    region_list = None if regions is None else [r.strip() for r in regions.split(",") if r.strip()]
    try:
        result = await list_lightsail_quotas(
            user, credential_id=credential_id, refresh=refresh, regions=region_list
        )
    except QuotaError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc
    return LightsailQuotaListOut(**result)


@router.get("/quotas/requests", response_model=LightsailQuotaRequestListOut)
async def get_lightsail_quota_requests(
    credential_id: int | None = Query(None),
    regions: str | None = Query(None, description="逗号分隔的区域列表；空=全部区域"),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> LightsailQuotaRequestListOut:
    region_list = None if regions is None else [r.strip() for r in regions.split(",") if r.strip()]
    try:
        result = await list_quota_requests(
            user, credential_id=credential_id, regions=region_list
        )
    except QuotaError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc
    return LightsailQuotaRequestListOut(**result)


@router.post("/quotas/request", response_model=LightsailQuotaRequestOut)
async def request_lightsail_quota(
    body: LightsailQuotaRequestIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> LightsailQuotaRequestOut:
    try:
        access_key_id, secret_access_key, cred = get_user_aws_keys_and_cred(
            user, body.credential_id
        )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(exc) or "凭证不可用") from exc

    try:
        info = await asyncio.to_thread(
            fetch_instance_quota, access_key_id, secret_access_key, body.region
        )
    except QuotaError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc

    current = info.get("quota")
    if info.get("adjustable") is False:
        raise HTTPException(status_code=400, detail="该区域的 Lightsail 配额不可调整")
    if current is not None and body.desired_value <= float(current):
        raise HTTPException(
            status_code=400,
            detail=f"申请值必须大于当前配额 {float(current):g} vCPU",
        )

    try:
        row = await asyncio.to_thread(
            request_quota_increase,
            access_key_id,
            secret_access_key,
            body.region,
            body.desired_value,
        )
    except QuotaError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc

    row.update(
        credential_id=cred.id,
        account_label=cred.account_label,
        region=body.region,
        current_value=row.get("current_value") or current,
    )
    status = row.get("status")
    try:
        db.add(
            OperationLog(
                user_id=user.id,
                action="request_quota_increase",
                region=body.region,
                target=row.get("id"),
                status="success" if status not in ("DENIED", "NOT_APPROVED") else "failed",
                message=(
                    f"desired={body.desired_value:g}, status={status or '-'}, "
                    f"case={row.get('case_id') or '-'}"
                ),
            )
        )
        db.commit()
    except Exception:  # noqa: BLE001 - 日志写入失败不影响申请结果
        db.rollback()
        logger.exception("write quota increase operation log failed")
    return LightsailQuotaRequestOut(**row)
