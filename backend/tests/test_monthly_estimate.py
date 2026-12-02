"""预计月费用按小时折算：月中创建的实例只计创建时刻到月末的小时数。"""

from datetime import datetime, timezone

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.models import AwsCredential, InstanceLifecycle, TrafficUsage, User
from app.services.credits import _lifecycle_traffic_overage, prorated_month_price


def _session_with_credential() -> tuple[Session, User, AwsCredential]:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = Session(engine)
    user = User(username="u", password_hash="x", is_admin=False)
    session.add(user)
    session.flush()
    credential = AwsCredential(
        user_id=user.id,
        access_key_id_enc="a",
        secret_access_key_enc="b",
        account_id="123456789012",
        is_default=True,
    )
    session.add(credential)
    session.commit()
    return session, user, credential


def test_traffic_overage_is_prorated_by_lifetime_and_capped_by_out(monkeypatch):
    session, user, credential = _session_with_credential()
    session.add_all(
        [
            InstanceLifecycle(
                user_id=user.id,
                credential_id=credential.id,
                region="ap-northeast-1",
                instance_name="small",
                bundle_id="small_3_0",
                monthly_price=12.0,
                first_seen_at=datetime(2026, 12, 2, 0, 0),
                last_seen_at=datetime(2026, 12, 3, 0, 0),
                terminated_at=datetime(2026, 12, 3, 0, 0),
            ),
            InstanceLifecycle(
                user_id=user.id,
                credential_id=credential.id,
                region="ap-northeast-1",
                instance_name="nano",
                bundle_id="nano_3_0",
                monthly_price=5.0,
                first_seen_at=datetime(2026, 12, 10, 0, 0),
                last_seen_at=datetime(2026, 12, 30, 0, 0),
                terminated_at=datetime(2026, 12, 30, 0, 0),
            ),
        ]
    )
    gb = 1024 ** 3
    session.add_all(
        [
            TrafficUsage(
                user_id=user.id,
                credential_id=credential.id,
                region="ap-northeast-1",
                instance_name="small",
                year_month="2026-12",
                network_in_bytes=40 * gb,
                network_out_bytes=60 * gb,
            ),
            TrafficUsage(
                user_id=user.id,
                credential_id=credential.id,
                region="ap-northeast-1",
                instance_name="nano",
                year_month="2026-12",
                network_in_bytes=0,
                network_out_bytes=1000 * gb,
            ),
        ]
    )
    session.commit()
    monkeypatch.setattr(
        "app.services.credits._bundle_transfer_map",
        lambda _cred, _region: {"small_3_0": 3072.0, "nano_3_0": 1024.0},
    )

    overage = _lifecycle_traffic_overage(
        session, user.id, [credential], datetime(2026, 12, 31, tzinfo=timezone.utc)
    )
    # small: 3072*24/744=99.10GB，100GB 超 0.90GB，出站 60GB 足够覆盖
    # nano: 1024*480/744=660.65GB，1000GB 超 339.35GB
    assert overage == 47.64


def test_traffic_overage_only_charges_outbound_excess(monkeypatch):
    session, user, credential = _session_with_credential()
    session.add(
        InstanceLifecycle(
            user_id=user.id,
            credential_id=credential.id,
            region="ap-northeast-1",
            instance_name="nano",
            bundle_id="nano_3_0",
            monthly_price=5.0,
            first_seen_at=datetime(2026, 12, 1, 0, 0),
            last_seen_at=datetime(2026, 12, 31, 0, 0),
        )
    )
    gb = 1024 ** 3
    session.add(
        TrafficUsage(
            user_id=user.id,
            credential_id=credential.id,
            region="ap-northeast-1",
            instance_name="nano",
            year_month="2026-12",
            network_in_bytes=1100 * gb,
            network_out_bytes=50 * gb,
        )
    )
    session.commit()
    monkeypatch.setattr(
        "app.services.credits._bundle_transfer_map",
        lambda _cred, _region: {"nano_3_0": 1024.0},
    )

    overage = _lifecycle_traffic_overage(
        session, user.id, [credential], datetime(2026, 12, 31, tzinfo=timezone.utc)
    )
    # 总量超 126GB，但只有 50GB 出站可计费：50 * 0.14 = 7.0
    assert overage == 7.0


def test_instance_created_before_month_counts_full_price():
    now = datetime(2026, 10, 20, tzinfo=timezone.utc)
    created = datetime(2026, 9, 10, tzinfo=timezone.utc)
    assert prorated_month_price(7.0, created, now) == 7.0


def test_instance_created_mid_month_is_prorated_by_hours():
    # 2026-10 共 31 天 = 744 小时；10-15 18:00 到 11-01 00:00 = 390 小时。
    now = datetime(2026, 10, 20, tzinfo=timezone.utc)
    created = datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc)
    assert round(prorated_month_price(7.0, created, now), 2) == round(7.0 * 390 / 744, 2)
    assert round(prorated_month_price(7.0, created, now), 2) == 3.67


def test_instance_created_after_month_has_zero_cost():
    now = datetime(2026, 10, 20, tzinfo=timezone.utc)
    created = datetime(2026, 11, 2, tzinfo=timezone.utc)
    assert prorated_month_price(7.0, created, now) == 0.0


def test_naive_created_at_is_treated_as_utc():
    now = datetime(2026, 10, 20, tzinfo=timezone.utc)
    naive = datetime(2026, 10, 1, 0, 0)
    assert prorated_month_price(7.0, naive, now) == 7.0
