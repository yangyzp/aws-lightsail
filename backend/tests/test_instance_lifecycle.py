"""实例生命周期：预计月费用要覆盖「月中被删除」的实例。"""

from datetime import datetime, timezone

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.models import AwsCredential, InstanceLifecycle, User
from app.services import credits
from app.services.lifecycle import close_missing, terminate_instance, track_instance


def _session() -> tuple[Session, User, AwsCredential]:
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
    session.flush()
    return session, user, credential


def _segment(
    session: Session,
    user: User,
    credential: AwsCredential,
    first_seen: datetime,
    last_seen: datetime,
    terminated: datetime | None,
    price: float = 12.0,
) -> None:
    session.add(
        InstanceLifecycle(
            user_id=user.id,
            credential_id=credential.id,
            region="ap-southeast-1",
            instance_name="demo",
            bundle_id="medium_2_0",
            monthly_price=price,
            first_seen_at=first_seen,
            last_seen_at=last_seen,
            terminated_at=terminated,
        )
    )
    session.commit()


def test_deleted_instance_is_prorated_until_termination():
    session, user, credential = _session()
    _segment(
        session,
        user,
        credential,
        datetime(2026, 11, 5),
        datetime(2026, 11, 10),
        datetime(2026, 11, 10),
    )
    # 11 月 720 小时，实例存活 5 天 = 120 小时，$12 * 120 / 720 = $2.00
    total = credits._lifecycle_month_cost(
        session, user.id, [credential.id], datetime(2026, 11, 20, tzinfo=timezone.utc)
    )
    assert total == 2.0


def test_active_instance_is_projected_to_month_end():
    session, user, credential = _session()
    _segment(
        session,
        user,
        credential,
        datetime(2026, 11, 5),
        datetime(2026, 11, 10),
        None,
    )
    total = credits._lifecycle_month_cost(
        session, user.id, [credential.id], datetime(2026, 11, 10, tzinfo=timezone.utc)
    )
    # 11-05 到 12-01 = 26 天；$12 * 26 / 30 = $10.40
    assert total == 10.4


def test_deleted_and_recreated_instances_are_summed():
    session, user, credential = _session()
    _segment(
        session,
        user,
        credential,
        datetime(2026, 11, 1),
        datetime(2026, 11, 5),
        datetime(2026, 11, 5),
    )
    _segment(
        session,
        user,
        credential,
        datetime(2026, 11, 10),
        datetime(2026, 11, 20),
        None,
    )
    total = credits._lifecycle_month_cost(
        session, user.id, [credential.id], datetime(2026, 11, 20, tzinfo=timezone.utc)
    )
    # 第一段 4 天 + 第二段 11-10 到 12-01 共 21 天 = 25 天；$12 * 25 / 30 = $10.00
    assert total == 10.0


def test_no_lifecycle_rows_returns_none_for_fallback():
    session, user, credential = _session()
    assert (
        credits._lifecycle_month_cost(
            session,
            user.id,
            [credential.id],
            datetime(2026, 11, 20, tzinfo=timezone.utc),
        )
        is None
    )


def test_recreated_instance_creates_a_new_segment():
    session, user, credential = _session()
    now = datetime(2026, 11, 1, tzinfo=timezone.utc)
    track_instance(
        session,
        user_id=user.id,
        credential_id=credential.id,
        region="ap-southeast-1",
        name="demo",
        bundle_id="medium_2_0",
        monthly_price=12.0,
        created_at=now,
        now=now,
    )
    session.commit()

    close_missing(
        session,
        user_id=user.id,
        credential_id=credential.id,
        region="ap-southeast-1",
        seen_names=set(),
        now=datetime(2026, 11, 2, tzinfo=timezone.utc),
    )
    session.commit()

    track_instance(
        session,
        user_id=user.id,
        credential_id=credential.id,
        region="ap-southeast-1",
        name="demo",
        bundle_id="medium_2_0",
        monthly_price=12.0,
        created_at=datetime(2026, 11, 3, tzinfo=timezone.utc),
        now=datetime(2026, 11, 3, tzinfo=timezone.utc),
    )
    session.commit()

    rows = session.query(InstanceLifecycle).order_by(InstanceLifecycle.id).all()
    assert len(rows) == 2
    assert rows[0].terminated_at == datetime(2026, 11, 1)
    assert rows[1].terminated_at is None


def test_terminate_instance_closes_active_segment_immediately():
    session, user, credential = _session()
    now = datetime(2026, 11, 1, tzinfo=timezone.utc)
    track_instance(
        session,
        user_id=user.id,
        credential_id=credential.id,
        region="ap-southeast-1",
        name="demo",
        bundle_id="medium_2_0",
        monthly_price=12.0,
        created_at=now,
        now=now,
    )
    session.commit()

    assert terminate_instance(
        session,
        user_id=user.id,
        credential_id=credential.id,
        region="ap-southeast-1",
        name="demo",
        now=datetime(2026, 11, 5, tzinfo=timezone.utc),
    )
    session.commit()

    row = session.query(InstanceLifecycle).one()
    assert row.terminated_at == datetime(2026, 11, 5)
    assert not terminate_instance(
        session,
        user_id=user.id,
        credential_id=credential.id,
        region="ap-southeast-1",
        name="demo",
        now=datetime(2026, 11, 6, tzinfo=timezone.utc),
    )
