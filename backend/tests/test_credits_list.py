"""抵扣券列表接口：同账号多张券必须按到期顺序分摊月费用。"""

from datetime import datetime, timezone

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import Base
from app.models import AwsCredit, AwsCredential, User
from app.routers.credentials import list_credits


def _session_with_credits(remaining_by_credit: list[float]) -> tuple[Session, User, AwsCredential, list[AwsCredit]]:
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
    credits = []
    for index, remaining in enumerate(remaining_by_credit):
        credit = AwsCredit(
            user_id=user.id,
            credential_id=credential.id,
            account_id=credential.account_id,
            credit_id=f"credit-{index}",
            total_amount=100.0,
            remaining_amount=remaining,
            expires_at=datetime(2026 + index, 12, 31, tzinfo=timezone.utc),
        )
        session.add(credit)
        credits.append(credit)
    session.commit()
    return session, user, credential, credits


def test_list_credits_only_charges_the_coupon_that_pays(monkeypatch):
    session, user, _, credits = _session_with_credits([57.86, 50.0])
    monkeypatch.setattr(
        "app.routers.credentials.monthly_cost_by_account",
        lambda _user, account_ids, db=None: {account_id: 36.0 for account_id in account_ids},
    )
    result = {item.id: item for item in list_credits(credential_id=None, user=user, db=session)}
    assert result[credits[0].id].estimated_monthly_cost == 36.0
    assert result[credits[0].id].estimated_remaining_after_cost == 21.86
    # 先到期的券已覆盖本月费用，后面的券不再分摊，余额保持原值。
    assert result[credits[1].id].estimated_monthly_cost == 0.0
    assert result[credits[1].id].estimated_remaining_after_cost == 50.0


def test_filtered_list_still_allocates_across_same_account(monkeypatch):
    session, user, credential, credits = _session_with_credits([10.0])
    # 同一 AWS 账号下的另一组凭证，持有一张更晚到期的抵扣券。
    other = AwsCredential(
        user_id=user.id,
        access_key_id_enc="c",
        secret_access_key_enc="d",
        account_id="123456789012",
        is_default=False,
    )
    session.add(other)
    session.flush()
    later = AwsCredit(
        user_id=user.id,
        credential_id=other.id,
        account_id="123456789012",
        credit_id="later",
        total_amount=100.0,
        remaining_amount=100.0,
        expires_at=datetime(2027, 9, 15, tzinfo=timezone.utc),
    )
    session.add(later)
    session.commit()
    monkeypatch.setattr(
        "app.routers.credentials.monthly_cost_by_account",
        lambda _user, account_ids, db=None: {account_id: 36.0 for account_id in account_ids},
    )
    # 按凭证过滤只返回该凭证的券，但分摊仍以账号内全部券为准。
    filtered = list_credits(credential_id=credential.id, user=user, db=session)
    assert [item.id for item in filtered] == [credits[0].id]
    assert filtered[0].estimated_monthly_cost == 10.0
    everything = {item.id: item for item in list_credits(credential_id=None, user=user, db=session)}
    assert everything[later.id].estimated_monthly_cost == 26.0
    assert everything[later.id].estimated_remaining_after_cost == 74.0


def test_shortfall_rolls_to_later_coupon(monkeypatch):
    session, user, _, credits = _session_with_credits([10.0, 100.0])
    monkeypatch.setattr(
        "app.routers.credentials.monthly_cost_by_account",
        lambda _user, account_ids, db=None: {account_id: 36.0 for account_id in account_ids},
    )
    result = {item.id: item for item in list_credits(credential_id=None, user=user, db=session)}
    assert result[credits[0].id].estimated_remaining_after_cost == 0.0
    assert result[credits[1].id].estimated_monthly_cost == 26.0
    assert result[credits[1].id].estimated_remaining_after_cost == 74.0


def test_refresh_forces_cost_recalculation(monkeypatch):
    session, user, _, _ = _session_with_credits([10.0])
    calls: list[int] = []
    monkeypatch.setattr(
        "app.routers.credentials.invalidate_monthly_cost",
        lambda user_id: calls.append(user_id),
    )
    monkeypatch.setattr(
        "app.routers.credentials.monthly_cost_by_account",
        lambda _user, account_ids, db=None: {account_id: 0.0 for account_id in account_ids},
    )
    list_credits(credential_id=None, refresh=True, user=user, db=session)
    assert calls == [user.id]


def test_shortfall_negative_when_all_coupons_insufficient(monkeypatch):
    """所有券余额都覆盖不了本月费用时，显示真实费用并给出负数余额。"""
    session, user, _, credits = _session_with_credits([27.81])
    monkeypatch.setattr(
        "app.routers.credentials.monthly_cost_by_account",
        lambda _user, account_ids, db=None: {account_id: 72.0 for account_id in account_ids},
    )
    item = list_credits(credential_id=None, user=user, db=session)[0]
    assert item.estimated_monthly_cost == 72.0
    assert item.estimated_remaining_after_cost == -44.19


def test_after_cost_uses_current_remaining_not_estimated(monkeypatch):
    """预计抵扣后 = 当前剩余 − 本月分摊，不能用 AWS 的“预计剩余”。"""
    session, user, _, credits = _session_with_credits([27.81])
    credits[0].estimated_remaining = 0.0
    session.add(credits[0])
    session.commit()
    monkeypatch.setattr(
        "app.routers.credentials.monthly_cost_by_account",
        lambda _user, account_ids, db=None: {account_id: 12.0 for account_id in account_ids},
    )
    item = list_credits(credential_id=None, user=user, db=session)[0]
    assert item.estimated_remaining == 0.0
    assert item.estimated_used == 100.0
    assert item.estimated_monthly_cost == 12.0
    assert item.estimated_remaining_after_cost == 15.81


def test_settled_fields_are_exposed(monkeypatch):
    """列表接口返回“截至上次结算已用”及其结算月份。"""
    session, user, _, credits = _session_with_credits([27.81])
    credits[0].settled_used = 72.19
    credits[0].settled_through = "2026-10"
    session.add(credits[0])
    session.commit()
    monkeypatch.setattr(
        "app.routers.credentials.monthly_cost_by_account",
        lambda _user, account_ids, db=None: {account_id: 0.0 for account_id in account_ids},
    )
    item = list_credits(credential_id=None, user=user, db=session)[0]
    assert item.settled_used == 72.19
    assert item.settled_through == "2026-10"


def test_expires_at_is_returned_as_utc(monkeypatch):
    """到期时间按 UTC 返回，前端才能换算成浏览器本地日期。"""
    session, user, _, _ = _session_with_credits([10.0])
    monkeypatch.setattr(
        "app.routers.credentials.monthly_cost_by_account",
        lambda _user, account_ids, db=None: {account_id: 0.0 for account_id in account_ids},
    )
    item = list_credits(credential_id=None, user=user, db=session)[0]
    assert item.expires_at is not None
    assert item.expires_at.tzinfo is not None
    assert item.expires_at.isoformat().endswith("+00:00")
