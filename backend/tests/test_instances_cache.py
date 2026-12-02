"""实例列表扫描缓存：同一凭证重复请求只扫一次，refresh 强制重扫。"""

import asyncio
import time
from types import SimpleNamespace

from app.routers import instances as instances_router
from app.services import instance_cache
from app.services.lightsail import LightsailError


def _user():
    cred = SimpleNamespace(id=7, account_label="AWS01")
    return SimpleNamespace(id=1, credentials=[cred])


def _raw(name: str) -> dict:
    return {"name": name, "region": "us-east-1", "state": "running"}


def test_list_instances_uses_cache_and_refresh_bypasses(monkeypatch):
    calls = {"regions": 0, "instances": 0}

    def fake_regions(ak, sk):
        calls["regions"] += 1
        return [{"name": "us-east-1"}]

    def fake_list(ak, sk, region):
        calls["instances"] += 1
        return [_raw("box-1")]

    monkeypatch.setattr(instances_router, "get_user_aws_keys_and_cred", lambda user, cid=None: ("ak", "sk", user.credentials[0]))
    monkeypatch.setattr(instances_router.ls, "get_regions", fake_regions)
    monkeypatch.setattr(instances_router.ls, "list_instances_in_region", fake_list)
    monkeypatch.setattr(
        instances_router,
        "_to_out",
        lambda db, user, raw, cid, label: SimpleNamespace(
            name=raw["name"], region=raw["region"], credential_id=cid
        ),
    )

    user = _user()
    first = asyncio.run(instances_router.list_instances(credential_id=None, refresh=False, user=user, db=None))
    second = asyncio.run(instances_router.list_instances(credential_id=None, refresh=False, user=user, db=None))

    assert [i.name for i in first] == ["box-1"]
    assert [i.name for i in second] == ["box-1"]
    assert calls["instances"] == 1

    asyncio.run(instances_router.list_instances(credential_id=None, refresh=True, user=user, db=None))
    assert calls["instances"] == 2

    instance_cache.invalidate_user("lightsail", user.id)
    asyncio.run(instances_router.list_instances(credential_id=None, refresh=False, user=user, db=None))
    assert calls["instances"] == 3


def test_unavailable_regions_do_not_shorten_cache(monkeypatch):
    def fake_regions(ak, sk):
        return [{"name": "us-east-1"}, {"name": "ap-east-1"}]

    def fake_list(ak, sk, region):
        if region == "ap-east-1":
            raise LightsailError("AWS 错误 [UnrecognizedClientException]: invalid token", code="UnrecognizedClientException")
        return [_raw("box-1")]

    monkeypatch.setattr(instances_router, "get_user_aws_keys_and_cred", lambda user, cid=None: ("ak", "sk", user.credentials[0]))
    monkeypatch.setattr(instances_router.ls, "get_regions", fake_regions)
    monkeypatch.setattr(instances_router.ls, "list_instances_in_region", fake_list)
    monkeypatch.setattr(
        instances_router,
        "_to_out",
        lambda db, user, raw, cid, label: SimpleNamespace(
            name=raw["name"], region=raw["region"], credential_id=cid
        ),
    )

    user = _user()
    out = asyncio.run(instances_router.list_instances(credential_id=None, refresh=False, user=user, db=None))
    assert [i.name for i in out] == ["box-1"]

    entry = instance_cache._cache[("lightsail", user.id, 7)]
    assert entry[0] - time.monotonic() > 60 * 60
