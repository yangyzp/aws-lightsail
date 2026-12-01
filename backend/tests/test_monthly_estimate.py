"""预计月费用按小时折算：月中创建的实例只计创建时刻到月末的小时数。"""

from datetime import datetime, timezone

from app.services.credits import prorated_month_price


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
