"""AWS GetCredits 同步：收养手动记录、更新余额与预计剩余。"""

from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.models import AwsCredit, AwsCredential, User
from app.services.credits import monthly_forecast, sync_user_credits


@pytest.fixture(autouse=True)
def _stub_allocations(monkeypatch):
    """默认不访问真实的 GetCreditAllocationHistory，具体测试可覆盖。"""
    monkeypatch.setattr("app.services.credits.fetch_credit_allocations", lambda *_a, **_k: {})


def _session() -> tuple[Session, User, AwsCredential]:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = Session(engine)
    user = User(username="u", password_hash="x", is_admin=False)
    session.add(user)
    session.flush()
    credential = AwsCredential(
        user_id=user.id,
        access_key_id_enc="ak",
        secret_access_key_enc="sk",
        account_id="123456789012",
        is_default=True,
    )
    session.add(credential)
    session.commit()
    return session, user, credential


def _raw(
    credit_id: str,
    description: str,
    initial: float,
    remaining: float,
    estimated: float,
    end: datetime,
) -> dict:
    return {
        "creditId": credit_id,
        "description": description,
        "initialAmount": {"currencyAmount": str(initial), "currencyCode": "USD"},
        "remainingAmount": {"currencyAmount": str(remaining), "currencyCode": "USD"},
        "estimatedAmount": {"currencyAmount": str(estimated), "currencyCode": "USD"},
        "endDate": end,
        "creditStatus": "ENABLED",
        "applicableProductNames": ["Amazon Lightsail"],
    }


def test_sync_adopts_manual_credit_by_name(monkeypatch):
    session, user, credential = _session()
    manual = AwsCredit(
        user_id=user.id,
        credential_id=credential.id,
        account_id=credential.account_id,
        credit_id="AWS Free Tier",
        total_amount=100.0,
        remaining_amount=0.0,
        expires_at=datetime(2027, 9, 15, tzinfo=timezone.utc),
    )
    session.add(manual)
    session.commit()

    monkeypatch.setattr("app.services.credits.get_credential_keys", lambda _cred: ("ak", "sk"))
    monkeypatch.setattr(
        "app.services.credits.fetch_account_credits",
        lambda _ak, _sk, _account: [
            _raw(
                "10065879309",
                "AWS Free Tier",
                100.0,
                100.0,
                100.0,
                datetime(2027, 8, 15, tzinfo=timezone.utc),
            )
        ],
    )

    result = sync_user_credits(session, user)
    assert result["errors"] == []
    assert result["results"][0]["adopted"] == 1
    rows = session.query(AwsCredit).all()
    assert len(rows) == 1
    row = rows[0]
    assert row.credit_id == "10065879309"
    assert row.aws_credit_id == "10065879309"
    assert row.name == "AWS Free Tier"
    assert row.remaining_amount == 100.0
    assert row.estimated_remaining == 100.0
    assert row.status == "ENABLED"
    assert row.expires_at == datetime(2027, 8, 15)


def test_sync_updates_existing_aws_credit(monkeypatch):
    session, user, credential = _session()
    row = AwsCredit(
        user_id=user.id,
        credential_id=credential.id,
        account_id=credential.account_id,
        credit_id="10066558996",
        aws_credit_id="10066558996",
        name="AWS credits for H0",
        total_amount=100.0,
        remaining_amount=21.86,
        expires_at=datetime(2026, 12, 31, tzinfo=timezone.utc),
    )
    session.add(row)
    session.commit()

    monkeypatch.setattr("app.services.credits.get_credential_keys", lambda _cred: ("ak", "sk"))
    monkeypatch.setattr(
        "app.services.credits.fetch_account_credits",
        lambda _ak, _sk, _account: [
            _raw(
                "10066558996",
                "AWS credits for H0",
                100.0,
                88.15,
                45.25,
                datetime(2026, 12, 31, tzinfo=timezone.utc),
            )
        ],
    )

    result = sync_user_credits(session, user)
    assert result["results"][0]["updated"] == 1
    session.refresh(row)
    assert row.remaining_amount == 88.15
    assert row.estimated_remaining == 45.25
    assert row.status == "ENABLED"


def test_sync_reports_aws_error(monkeypatch):
    session, user, _credential = _session()
    monkeypatch.setattr("app.services.credits.get_credential_keys", lambda _cred: ("ak", "sk"))

    def _boom(_ak: str, _sk: str, _account: str) -> list[dict]:
        raise RuntimeError("AWS 错误 [AccessDeniedException]: not authorized")

    monkeypatch.setattr("app.services.credits.fetch_account_credits", _boom)

    result = sync_user_credits(session, user)
    assert result["synced"] == 0
    assert result["errors"][0]["error"].startswith("AWS 错误 [AccessDeniedException]")


def test_sync_stores_settled_usage(monkeypatch):
    """同步时写入“截至上次结算已用”，并记录结算到的月份。"""
    session, user, credential = _session()
    row = AwsCredit(
        user_id=user.id,
        credential_id=credential.id,
        account_id=credential.account_id,
        credit_id="10066558996",
        aws_credit_id="10066558996",
        name="AWS credits for H0",
        total_amount=100.0,
        remaining_amount=27.81,
    )
    session.add(row)
    session.commit()

    monkeypatch.setattr("app.services.credits.get_credential_keys", lambda _cred: ("ak", "sk"))
    monkeypatch.setattr(
        "app.services.credits.fetch_account_credits",
        lambda _ak, _sk, _account: [
            _raw(
                "10066558996",
                "AWS credits for H0",
                100.0,
                27.81,
                0.0,
                datetime(2026, 12, 31, tzinfo=timezone.utc),
            )
        ],
    )
    monkeypatch.setattr(
        "app.services.credits.fetch_credit_allocations",
        lambda _ak, _sk, _account: {"10066558996": (72.19, "2026-10")},
    )
    sync_user_credits(session, user)

    session.refresh(row)
    assert row.settled_used == 72.19
    assert row.settled_through == "2026-10"


def test_synced_expiry_drives_waterfall_order(monkeypatch):
    """同步后按到期时间排序：先到期的券先抵扣，后面的券为 0。"""
    session, user, credential = _session()
    session.add(
        AwsCredit(
            user_id=user.id,
            credential_id=credential.id,
            account_id=credential.account_id,
            credit_id="AWS Free Tier",
            total_amount=100.0,
            remaining_amount=100.0,
        )
    )
    session.commit()

    monkeypatch.setattr("app.services.credits.get_credential_keys", lambda _cred: ("ak", "sk"))
    monkeypatch.setattr(
        "app.services.credits.fetch_account_credits",
        lambda _ak, _sk, _account: [
            _raw(
                "10066558996",
                "AWS credits for H0 joint hackathon series with Vercel- Request 2 of 4",
                100.0,
                88.15,
                45.25,
                datetime(2026, 12, 31, tzinfo=timezone.utc),
            ),
            _raw(
                "10065879309",
                "AWS Free Tier",
                100.0,
                100.0,
                0.0,
                datetime(2027, 8, 15, tzinfo=timezone.utc),
            ),
        ],
    )
    sync_user_credits(session, user)

    rows = session.query(AwsCredit).order_by(AwsCredit.expires_at.asc()).all()
    assert [row.name for row in rows] == [
        "AWS credits for H0 joint hackathon series with Vercel- Request 2 of 4",
        "AWS Free Tier",
    ]
    assert rows[0].expires_at == datetime(2026, 12, 31)
    forecast = monthly_forecast(rows, 36.0)
    assert forecast[rows[0].id] == (36.0, 52.15)
    assert forecast[rows[1].id] == (0.0, 100.0)
