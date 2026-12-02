from app.services import instance_cache


def test_cache_hit_and_expiry(monkeypatch):
    instance_cache.clear()
    instance_cache.put("lightsail", 1, 2, ("payload", []), has_errors=False)
    assert instance_cache.get("lightsail", 1, 2) == ("payload", [])

    # 模拟过期
    import time

    key = ("lightsail", 1, 2)
    instance_cache._cache[key] = (time.monotonic() - 1, ("payload", []))
    assert instance_cache.get("lightsail", 1, 2) is None


def test_error_result_uses_short_ttl():
    instance_cache.clear()
    instance_cache.put("ec2", 1, 2, ("payload", ["err"]), has_errors=True)
    expires_at = instance_cache._cache[("ec2", 1, 2)][0]

    import time

    remaining = expires_at - time.monotonic()
    assert 0 < remaining <= instance_cache.ERROR_TTL_SECONDS + 1


def test_invalidate_only_affects_kind_and_user():
    instance_cache.clear()
    instance_cache.put("lightsail", 1, 2, "ls-1", False)
    instance_cache.put("lightsail", 1, 3, "ls-2", False)
    instance_cache.put("ec2", 1, 2, "ec2-1", False)
    instance_cache.put("lightsail", 9, 2, "other", False)

    instance_cache.invalidate_user("lightsail", 1)

    assert instance_cache.get("lightsail", 1, 2) is None
    assert instance_cache.get("lightsail", 1, 3) is None
    assert instance_cache.get("ec2", 1, 2) == "ec2-1"
    assert instance_cache.get("lightsail", 9, 2) == "other"
