"""删除 AWS 凭证：关联的实例设置/流量/抵扣券应随外键级联删除，而不是把 credential_id 置 NULL。"""

from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app.database import Base
from app.models import AwsCredit, AwsCredential, InstanceSetting, TrafficUsage, User
from app.routers.credentials import delete_credential


def _session() -> Session:
    engine = create_engine("sqlite://")

    @event.listens_for(engine, "connect")
    def _fk_pragma(dbapi_connection, _record):  # noqa: ANN001
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    return Session(engine)


def _credential(session: Session, user: User, label: str, is_default: bool = False) -> AwsCredential:
    credential = AwsCredential(
        user_id=user.id,
        access_key_id_enc="ak",
        secret_access_key_enc="sk",
        account_label=label,
        account_id="123456789012",
        is_default=is_default,
    )
    session.add(credential)
    session.commit()
    return credential


def test_delete_credential_cascades_related_rows():
    session = _session()
    user = User(username="u", password_hash="x")
    session.add(user)
    session.flush()
    credential = _credential(session, user, "a", is_default=True)
    session.add_all(
        [
            AwsCredit(
                user_id=user.id,
                credential_id=credential.id,
                account_id="123456789012",
                credit_id="c1",
            ),
            InstanceSetting(
                user_id=user.id,
                credential_id=credential.id,
                region="us-east-1",
                instance_name="i1",
            ),
            TrafficUsage(
                user_id=user.id,
                credential_id=credential.id,
                region="us-east-1",
                instance_name="i1",
                year_month="2026-11",
            ),
        ]
    )
    session.commit()

    assert delete_credential(credential.id, user=user, db=session) == {"message": "已删除凭证"}
    assert session.query(AwsCredential).count() == 0
    assert session.query(AwsCredit).count() == 0
    assert session.query(InstanceSetting).count() == 0
    assert session.query(TrafficUsage).count() == 0


def test_delete_default_credential_promotes_another():
    session = _session()
    user = User(username="u", password_hash="x")
    session.add(user)
    session.flush()
    first = _credential(session, user, "a", is_default=True)
    second = _credential(session, user, "b")

    delete_credential(first.id, user=user, db=session)

    session.refresh(second)
    assert second.is_default is True
