from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError

from app.services import lightsail as ls
from app.services import quotas


class FakeQuotaClient:
    def __init__(self, quota=None, pages=None, fail_get=False):
        self.quota = quota
        self.pages = pages or []
        self.fail_get = fail_get

    def get_service_quota(self, **kwargs):
        if self.fail_get:
            raise ClientError(
                {"Error": {"Code": "NoSuchResourceException", "Message": "not found"}},
                "GetServiceQuota",
            )
        return {"Quota": self.quota}

    def list_service_quotas(self, **kwargs):
        return {"Quotas": self.pages}


@pytest.fixture(autouse=True)
def _clear_cache():
    quotas._quota_cache.clear()
    quotas._region_cache.clear()
    yield
    quotas._quota_cache.clear()
    quotas._region_cache.clear()


def test_fetch_instance_quota_reads_vcpu_value(monkeypatch):
    client = FakeQuotaClient(
        quota={
            "QuotaCode": "L-4259AF9B",
            "QuotaName": "Instances",
            "Value": 20,
            "Adjustable": True,
            "Unit": "None",
        }
    )
    monkeypatch.setattr(quotas.ls, "make_service_quotas_client", lambda *a, **k: client)
    info = quotas.fetch_instance_quota("ak", "sk", "ap-southeast-1")
    assert info["quota"] == 20.0
    assert info["unit"] == "vCPU"
    assert info["adjustable"] is True
    assert info["quota_code"] == "L-4259AF9B"


def test_fetch_instance_quota_falls_back_to_list(monkeypatch):
    client = FakeQuotaClient(
        pages=[
            {"QuotaCode": "L-OTHER", "QuotaName": "Other", "Value": 1},
            {"QuotaCode": "L-4259AF9B", "QuotaName": "Instances", "Value": 32, "Adjustable": True},
        ],
        fail_get=True,
    )
    monkeypatch.setattr(quotas.ls, "make_service_quotas_client", lambda *a, **k: client)
    info = quotas.fetch_instance_quota("ak", "sk", "us-east-1")
    assert info["quota"] == 32.0


def test_fetch_instance_quota_missing_raises(monkeypatch):
    client = FakeQuotaClient(pages=[], fail_get=True)
    monkeypatch.setattr(quotas.ls, "make_service_quotas_client", lambda *a, **k: client)
    with pytest.raises(quotas.QuotaError):
        quotas.fetch_instance_quota("ak", "sk", "us-east-1")


def test_quota_list_caches_and_refresh_bypasses(monkeypatch):
    calls = {"count": 0}

    def fake_fetch(ak, sk, region):
        calls["count"] += 1
        return {
            "quota": 20.0,
            "unit": "vCPU",
            "adjustable": True,
            "quota_code": "L-4259AF9B",
        }

    cred = SimpleNamespace(id=7, account_label="AWS01")
    user = SimpleNamespace(credentials=[cred])
    monkeypatch.setattr(quotas, "get_credential_keys", lambda c: ("ak", "sk"))
    monkeypatch.setattr(quotas, "_regions", lambda ak, sk: ["ap-southeast-1", "us-east-1"])
    monkeypatch.setattr(quotas, "fetch_instance_quota", fake_fetch)

    first = asyncio.run(quotas.list_lightsail_quotas(user))
    assert calls["count"] == 2
    assert {row["region"] for row in first["items"]} == {"ap-southeast-1", "us-east-1"}
    assert all(row["quota"] == 20.0 for row in first["items"])

    second = asyncio.run(quotas.list_lightsail_quotas(user))
    assert calls["count"] == 2  # 30 天内命中缓存
    assert second["items"][0]["fetched_at"] is not None

    asyncio.run(quotas.list_lightsail_quotas(user, refresh=True))
    assert calls["count"] == 4  # 强制刷新


def test_quota_list_filters_to_requested_regions(monkeypatch):
    calls: list[str] = []

    def fake_fetch(ak, sk, region):
        calls.append(region)
        return {
            "quota": 20.0,
            "unit": "vCPU",
            "adjustable": True,
            "quota_code": "L-4259AF9B",
        }

    cred = SimpleNamespace(id=7, account_label="AWS01")
    user = SimpleNamespace(credentials=[cred])
    monkeypatch.setattr(quotas, "get_credential_keys", lambda c: ("ak", "sk"))
    monkeypatch.setattr(
        quotas, "_regions", lambda ak, sk: ["ap-northeast-1", "ap-southeast-1", "us-east-1"]
    )
    monkeypatch.setattr(quotas, "fetch_instance_quota", fake_fetch)

    result = asyncio.run(
        quotas.list_lightsail_quotas(user, regions=["ap-southeast-1"])
    )
    assert calls == ["ap-southeast-1"]
    assert [row["region"] for row in result["items"]] == ["ap-southeast-1"]

    empty = asyncio.run(quotas.list_lightsail_quotas(user, regions=[]))
    assert empty["items"] == []


def test_instance_payload_includes_vcpu_count(monkeypatch):
    monkeypatch.setattr(ls, "make_client", lambda *a, **k: object())
    monkeypatch.setattr(
        ls,
        "_paginate_instances",
        lambda client: [
            {
                "name": "x",
                "state": {"name": "running"},
                "bundleId": "small_2_0",
                "hardware": {"cpuCount": 2},
                "location": {"regionName": "ap-southeast-1"},
            }
        ],
    )
    monkeypatch.setattr(ls, "_paginate_static_ips", lambda client: [])
    rows = ls.list_instances_in_region("ak", "sk", "ap-southeast-1")
    assert rows[0]["vcpu_count"] == 2


def test_request_quota_increase_formats_request(monkeypatch):
    captured: dict = {}

    class FakeClient:
        def request_service_quota_increase(self, **kwargs):
            captured.update(kwargs)
            return {
                "RequestedQuota": {
                    "Id": "req-1",
                    "Status": "PENDING",
                    "DesiredValue": 40.0,
                    "CurrentValue": 20.0,
                    "QuotaName": "Instances",
                    "QuotaCode": "L-4259AF9B",
                    "Created": 1767225600.0,
                    "LastUpdated": 1767225600.0,
                }
            }

    monkeypatch.setattr(quotas.ls, "make_service_quotas_client", lambda *a, **k: FakeClient())
    row = quotas.request_quota_increase("ak", "sk", "ap-northeast-1", 40)

    assert captured["ServiceCode"] == "lightsail"
    assert captured["QuotaCode"] == "L-4259AF9B"
    assert captured["DesiredValue"] == 40.0
    assert captured["SupportCaseAllowed"] is True
    assert row["id"] == "req-1"
    assert row["status"] == "PENDING"
    assert row["created_at"] is not None and row["created_at"].tzinfo is not None


def test_request_quota_increase_wraps_aws_error(monkeypatch):
    class FakeClient:
        def request_service_quota_increase(self, **kwargs):
            raise ClientError(
                {
                    "Error": {
                        "Code": "ResourceAlreadyExistsException",
                        "Message": "A pending request already exists",
                    }
                },
                "RequestServiceQuotaIncrease",
            )

    monkeypatch.setattr(quotas.ls, "make_service_quotas_client", lambda *a, **k: FakeClient())
    with pytest.raises(quotas.QuotaError) as exc:
        quotas.request_quota_increase("ak", "sk", "ap-northeast-1", 40)
    assert "ResourceAlreadyExistsException" in str(exc.value)


def test_list_quota_requests_returns_rows(monkeypatch):
    class FakeClient:
        def list_requested_service_quota_change_history_by_quota(self, **kwargs):
            return {
                "RequestedQuotas": [
                    {
                        "Id": "req-2",
                        "Status": "APPROVED",
                        "DesiredValue": 32.0,
                        "CurrentValue": 20.0,
                        "Created": 1767225600.0,
                        "LastUpdated": 1767225600.0,
                    }
                ]
            }

    cred = SimpleNamespace(id=7, account_label="AWS01")
    user = SimpleNamespace(credentials=[cred])
    monkeypatch.setattr(quotas, "get_credential_keys", lambda c: ("ak", "sk"))
    monkeypatch.setattr(quotas, "_regions", lambda ak, sk: ["ap-northeast-1"])
    monkeypatch.setattr(quotas.ls, "make_service_quotas_client", lambda *a, **k: FakeClient())

    result = asyncio.run(quotas.list_quota_requests(user))
    assert len(result["items"]) == 1
    assert result["items"][0]["credential_id"] == 7
    assert result["items"][0]["region"] == "ap-northeast-1"
    assert result["items"][0]["status"] == "APPROVED"
    assert result["errors"] == []
