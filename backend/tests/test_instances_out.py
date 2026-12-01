from types import SimpleNamespace

from app.routers import instances as instances_router


def test_to_out_keeps_vcpu_count(monkeypatch):
    monkeypatch.setattr(instances_router, "get_setting", lambda *a, **k: None)
    monkeypatch.setattr(instances_router, "traffic_for_instance", lambda *a, **k: None)
    monkeypatch.setattr(instances_router, "effective_limit_gb", lambda *a, **k: None)
    monkeypatch.setattr(instances_router, "effective_auto_stop", lambda *a, **k: False)

    out = instances_router._to_out(
        None,
        SimpleNamespace(id=1),
        {"region": "ap-southeast-1", "name": "x", "vcpu_count": 2},
        credential_id=5,
        account_label="AWS01",
    )

    assert out.vcpu_count == 2
    assert out.credential_id == 5
