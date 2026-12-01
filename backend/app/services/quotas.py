from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from time import monotonic
from typing import Any

from app.models import User
from app.services import lightsail as ls
from app.services.traffic import get_credential_keys

logger = logging.getLogger(__name__)

# Lightsail「Instances」配额的单位是 vCPU（不是实例个数），默认每区域 20 vCPU。
# 配额很少变化，Service Quotas 调用按区域缓存 30 天；页面上的「刷新配额」可强制重查。
QUOTA_TTL_SECONDS = 30 * 24 * 60 * 60
QUOTA_UNIT = "vCPU"

_quota_cache: dict[tuple[int, str], tuple[float, dict[str, Any], datetime]] = {}
_region_cache: dict[int, tuple[float, list[str]]] = {}


class QuotaError(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def _error_message(exc: Exception) -> str:
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        err = response.get("Error") or {}
        code = err.get("Code") or ""
        message = err.get("Message") or str(exc)
        return f"AWS 错误 [{code}]: {message}" if code else message
    return str(exc) or exc.__class__.__name__


def _quota_from_list(sq) -> dict[str, Any] | None:
    token: str | None = None
    while True:
        kwargs: dict[str, Any] = {"ServiceCode": "lightsail"}
        if token:
            kwargs["NextToken"] = token
        resp = sq.list_service_quotas(**kwargs)
        for quota in resp.get("Quotas") or []:
            if (
                quota.get("QuotaCode") == ls.LIGHTSAIL_QUOTA_INSTANCES_VCPU
                or quota.get("QuotaName") == "Instances"
            ):
                return quota
        token = resp.get("NextToken")
        if not token:
            return None


def fetch_instance_quota(access_key_id: str, secret_access_key: str, region: str) -> dict[str, Any]:
    client = ls.make_service_quotas_client(access_key_id, secret_access_key, region)
    quota: dict[str, Any] | None = None
    try:
        quota = client.get_service_quota(
            ServiceCode="lightsail", QuotaCode=ls.LIGHTSAIL_QUOTA_INSTANCES_VCPU
        ).get("Quota")
    except Exception:  # noqa: BLE001 - 回退到 list 查询
        quota = None
    if not quota:
        quota = _quota_from_list(client)
    if not quota:
        raise QuotaError("未能读取 Lightsail Instances(vCPU) 配额")
    value = quota.get("Value")
    return {
        "quota": float(value) if value is not None else None,
        # Service Quotas 里该配额的 Unit 字段是字符串 "None"，实际单位是 vCPU。
        "unit": QUOTA_UNIT,
        "adjustable": quota.get("Adjustable"),
        "quota_code": quota.get("QuotaCode") or ls.LIGHTSAIL_QUOTA_INSTANCES_VCPU,
    }


def _regions(access_key_id: str, secret_access_key: str) -> list[str]:
    return [r["name"] for r in ls.get_regions(access_key_id, secret_access_key) if r.get("name")]


async def list_lightsail_quotas(
    user: User,
    credential_id: int | None = None,
    refresh: bool = False,
    regions: list[str] | None = None,
) -> dict[str, Any]:
    region_filter = None if regions is None else {r.strip() for r in regions if r.strip()}
    credentials = [
        c for c in user.credentials if credential_id is None or c.id == credential_id
    ]
    if not user.credentials:
        raise QuotaError("请先绑定 AWS 凭证")
    if credential_id is not None and not credentials:
        raise QuotaError("凭证不存在")

    sem = asyncio.Semaphore(6)
    items: list[dict[str, Any]] = []
    errors: list[str] = []

    async def fetch_region(
        cred, ak: str, sk: str, region: str
    ) -> dict[str, Any]:
        key = (cred.id, region)
        if not refresh:
            hit = _quota_cache.get(key)
            if hit and monotonic() - hit[0] < QUOTA_TTL_SECONDS:
                info, fetched = hit[1], hit[2]
                return {
                    "credential_id": cred.id,
                    "account_label": cred.account_label,
                    "region": region,
                    "fetched_at": fetched,
                    "error": None,
                    **info,
                }

        async with sem:
            try:
                info = await asyncio.to_thread(fetch_instance_quota, ak, sk, region)
            except Exception as exc:  # noqa: BLE001
                return {
                    "credential_id": cred.id,
                    "account_label": cred.account_label,
                    "region": region,
                    "quota": None,
                    "unit": QUOTA_UNIT,
                    "adjustable": None,
                    "quota_code": ls.LIGHTSAIL_QUOTA_INSTANCES_VCPU,
                    "fetched_at": datetime.now(timezone.utc),
                    "error": _error_message(exc),
                }

        fetched = datetime.now(timezone.utc)
        _quota_cache[key] = (monotonic(), info, fetched)
        return {
            "credential_id": cred.id,
            "account_label": cred.account_label,
            "region": region,
            "fetched_at": fetched,
            "error": None,
            **info,
        }

    async def fetch_credential(cred) -> list[dict[str, Any]]:
        try:
            ak, sk = get_credential_keys(cred)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"凭证#{cred.id}: {_error_message(exc)}")
            return []

        cached_regions = _region_cache.get(cred.id)
        if cached_regions and monotonic() - cached_regions[0] < QUOTA_TTL_SECONDS:
            regions = cached_regions[1]
        else:
            try:
                regions = await asyncio.to_thread(_regions, ak, sk)
                _region_cache[cred.id] = (monotonic(), regions)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"凭证#{cred.id}: 获取区域列表失败: {_error_message(exc)}")
                return []

        if region_filter is not None:
            regions = [region for region in regions if region in region_filter]
            if not regions:
                return []

        return await asyncio.gather(
            *(fetch_region(cred, ak, sk, region) for region in regions)
        )

    gathered = await asyncio.gather(*(fetch_credential(c) for c in credentials))
    for rows in gathered:
        items.extend(rows)

    items.sort(key=lambda x: (x["credential_id"], x["region"]))
    return {
        "items": items,
        "errors": errors,
        "scanned_at": datetime.now(timezone.utc),
    }


def _timestamp(value: Any) -> datetime | None:
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc) if value else None
    except (TypeError, ValueError, OSError):
        return None


def _request_row(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": raw.get("Id"),
        "status": raw.get("Status"),
        "desired_value": raw.get("DesiredValue"),
        "current_value": raw.get("CurrentValue"),
        "case_id": raw.get("CaseId"),
        "quota_name": raw.get("QuotaName"),
        "quota_code": raw.get("QuotaCode") or ls.LIGHTSAIL_QUOTA_INSTANCES_VCPU,
        "created_at": _timestamp(raw.get("Created")),
        "last_updated_at": _timestamp(raw.get("LastUpdated")),
        "error": None,
    }


def request_quota_increase(
    access_key_id: str, secret_access_key: str, region: str, desired_value: float
) -> dict[str, Any]:
    """向 AWS Service Quotas 提交 Lightsail Instances(vCPU) 提额申请。"""
    client = ls.make_service_quotas_client(access_key_id, secret_access_key, region)
    try:
        resp = client.request_service_quota_increase(
            ServiceCode="lightsail",
            QuotaCode=ls.LIGHTSAIL_QUOTA_INSTANCES_VCPU,
            DesiredValue=float(desired_value),
            # 默认允许 AWS 在需要时转人工 Support 工单；设为 False 时部分请求会直接被拒。
            SupportCaseAllowed=True,
        )
    except Exception as exc:  # noqa: BLE001
        raise QuotaError(_error_message(exc)) from exc
    return _request_row(resp.get("RequestedQuota") or {})


async def list_quota_requests(
    user: User,
    credential_id: int | None = None,
    regions: list[str] | None = None,
) -> dict[str, Any]:
    """查询各区域最近的 Lightsail 配额提额申请状态。"""
    if not user.credentials:
        raise QuotaError("请先绑定 AWS 凭证")
    credentials = [
        c for c in user.credentials if credential_id is None or c.id == credential_id
    ]
    if credential_id is not None and not credentials:
        raise QuotaError("凭证不存在")

    region_filter = None if regions is None else {r.strip() for r in regions if r.strip()}
    sem = asyncio.Semaphore(4)
    items: list[dict[str, Any]] = []
    errors: list[str] = []

    async def fetch_region(cred, ak: str, sk: str, region: str) -> None:
        async with sem:
            try:
                client = ls.make_service_quotas_client(ak, sk, region)
                resp = await asyncio.to_thread(
                    client.list_requested_service_quota_change_history_by_quota,
                    ServiceCode="lightsail",
                    QuotaCode=ls.LIGHTSAIL_QUOTA_INSTANCES_VCPU,
                    MaxResults=10,
                )
            except Exception as exc:  # noqa: BLE001
                errors.append(f"凭证#{cred.id}/{region}: {_error_message(exc)}")
                return
        for raw in resp.get("RequestedQuotas") or []:
            row = _request_row(raw)
            row.update(
                credential_id=cred.id,
                account_label=cred.account_label,
                region=region,
            )
            items.append(row)

    async def fetch_credential(cred) -> None:
        try:
            ak, sk = get_credential_keys(cred)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"凭证#{cred.id}: {_error_message(exc)}")
            return

        cached_regions = _region_cache.get(cred.id)
        if cached_regions and monotonic() - cached_regions[0] < QUOTA_TTL_SECONDS:
            credential_regions = cached_regions[1]
        else:
            try:
                credential_regions = await asyncio.to_thread(_regions, ak, sk)
                _region_cache[cred.id] = (monotonic(), credential_regions)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"凭证#{cred.id}: 获取区域列表失败: {_error_message(exc)}")
                return

        if region_filter is not None:
            credential_regions = [r for r in credential_regions if r in region_filter]
        await asyncio.gather(
            *(fetch_region(cred, ak, sk, region) for region in credential_regions)
        )

    await asyncio.gather(*(fetch_credential(c) for c in credentials))
    items.sort(key=lambda x: (x["credential_id"], x["region"], str(x.get("last_updated_at") or "")))
    return {"items": items, "errors": errors}
