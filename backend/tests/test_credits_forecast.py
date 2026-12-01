"""抵扣券按到期顺序瀑布式分摊月费用的单元测试。"""

from datetime import datetime, timezone

from app.models import AwsCredit
from app.services.credits import forecast_remaining, monthly_forecast
from app.services.traffic import current_year_month


def _credit(
    credit_id: int,
    remaining: float,
    expires_at: datetime | None,
    applied_month: str | None = None,
    applied_amount: float | None = None,
) -> AwsCredit:
    return AwsCredit(
        id=credit_id,
        user_id=1,
        credential_id=1,
        account_id="123456789012",
        credit_id=f"credit-{credit_id}",
        total_amount=100.0,
        remaining_amount=remaining,
        expires_at=expires_at,
        last_applied_year_month=applied_month,
        last_applied_amount=applied_amount,
    )


def test_earlier_credit_absorbs_cost_and_later_credit_stays_unchanged():
    earlier = _credit(1, 57.86, datetime(2026, 12, 31, tzinfo=timezone.utc))
    later = _credit(2, 50.0, datetime(2027, 9, 15, tzinfo=timezone.utc))
    # 第二个券在输入顺序上靠后，但费用应优先落在先到期的券上。
    forecast = monthly_forecast([later, earlier], 36.0)
    assert forecast[1] == (36.0, 21.86)
    assert forecast[2] == (0.0, 50.0)


def test_shortfall_rolls_over_to_next_credit():
    earlier = _credit(1, 10.0, datetime(2026, 12, 31, tzinfo=timezone.utc))
    later = _credit(2, 100.0, datetime(2027, 9, 15, tzinfo=timezone.utc))
    forecast = monthly_forecast([earlier, later], 36.0)
    assert forecast[1] == (10.0, 0.0)
    assert forecast[2] == (26.0, 74.0)


def test_zero_cost_keeps_every_balance():
    first = _credit(1, 57.86, datetime(2026, 12, 31, tzinfo=timezone.utc))
    second = _credit(2, 12.34, datetime(2027, 9, 15, tzinfo=timezone.utc))
    forecast = monthly_forecast([first, second], 0.0)
    assert forecast[1] == (0.0, 57.86)
    assert forecast[2] == (0.0, 12.34)


def test_credit_without_expiry_is_used_last():
    no_expiry = _credit(1, 100.0, None)
    expiring = _credit(2, 10.0, datetime(2026, 12, 31, tzinfo=timezone.utc))
    forecast = monthly_forecast([no_expiry, expiring], 36.0)
    assert forecast[2] == (10.0, 0.0)
    assert forecast[1] == (26.0, 74.0)


def test_legacy_applied_markers_are_ignored():
    ym = current_year_month()
    applied = _credit(1, 88.15, datetime(2026, 12, 31, tzinfo=timezone.utc), ym, 36.0)
    # 旧版本会把估算费用写进余额；现在余额以 AWS 为准，预测必须重新按剩余金额计算。
    forecast = monthly_forecast([applied], 36.0)
    assert forecast[1] == (36.0, 52.15)


def test_global_shortfall_goes_to_first_positive_credit():
    only = _credit(1, 27.81, datetime(2026, 12, 31, tzinfo=timezone.utc))
    # 账号本月预计费用 72，但券只剩 27.81：缺口记到这张券上，便于提示补充。
    forecast = monthly_forecast([only], 72.0)
    assert forecast[1] == (72.0, -44.19)


def test_forecast_remaining_returns_projected_balance_only():
    earlier = _credit(1, 57.86, datetime(2026, 12, 31, tzinfo=timezone.utc))
    later = _credit(2, 50.0, datetime(2027, 9, 15, tzinfo=timezone.utc))
    assert forecast_remaining([earlier, later], 36.0) == {1: 21.86, 2: 50.0}
