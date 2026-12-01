"""AWS 促销码兑换抵扣券。"""

from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.models import AwsCredential, OperationLog, User
from app.routers.credentials import redeem_credits
from app.schemas import CreditRedeemRequest
from app.services import credits


def test_redeem_credit_calls_billing_api(monkeypatch):
    calls = []

    class FakeClient:
        def redeem_credits(self, **kwargs):
            calls.append(kwargs)

    monkeypatch.setattr(credits, "_billing_client", lambda ak, sk: FakeClient())
    credits.redeem_credit("ak", "sk", "PROMO-123")
    assert calls == [{"promoCode": "PROMO-123"}]


def test_redeem_credit_wraps_aws_error(monkeypatch):
    class FakeClient:
        def redeem_credits(self, **kwargs):
            raise ClientError(
                {"Error": {"Code": "ValidationException", "Message": "The promo code is invalid."}},
                "RedeemCredits",
            )

    monkeypatch.setattr(credits, "_billing_client", lambda ak, sk: FakeClient())
    with pytest.raises(RuntimeError) as exc:
        credits.redeem_credit("ak", "sk", "BAD")
    assert "ValidationException" in str(exc.value)
    assert "promo code is invalid" in str(exc.value)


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
    session.commit()
    return session, user, credential


def test_redeem_endpoint_syncs_and_logs(monkeypatch):
    session, user, credential = _session()
    calls = []
    monkeypatch.setattr("app.routers.credentials.decrypt_secret", lambda value: value)
    monkeypatch.setattr(
        "app.routers.credentials.redeem_credit",
        lambda ak, sk, code: calls.append((ak, sk, code)),
    )
    monkeypatch.setattr(
        "app.routers.credentials.sync_user_credits",
        lambda db, u, cid: {"synced": 2, "errors": []},
    )
    result = redeem_credits(
        CreditRedeemRequest(credential_id=credential.id, promo_code="  PROMO-123  "),
        user=user,
        db=session,
    )
    assert calls == [("a", "b", "PROMO-123")]
    assert result["synced"] == 2
    log = session.query(OperationLog).filter(OperationLog.action == "redeem_credit").one()
    assert log.status == "success"
    assert "PROMO" not in log.message  # 日志只记录脱敏后的兑换码


def test_redeem_endpoint_missing_credential():
    session, user, _ = _session()
    with pytest.raises(Exception) as exc:
        redeem_credits(
            CreditRedeemRequest(credential_id=999, promo_code="X"),
            user=user,
            db=session,
        )
    assert getattr(exc.value, "status_code", None) == 404


def test_redeem_error_message_mapping():
    from app.routers.credentials import _redeem_error_message

    assert "billing:RedeemCredits" in _redeem_error_message("AWS 错误 [AccessDeniedException]: denied")
    assert "已经被使用过" in _redeem_error_message("AWS 错误 [ValidationException]: code already redeemed")
    assert "资格" in _redeem_error_message("AWS 错误 [ValidationException]: account is not eligible")
    assert "无效" in _redeem_error_message("AWS 错误 [ValidationException]: promo code not found")
