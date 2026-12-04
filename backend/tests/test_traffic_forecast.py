from datetime import datetime, timezone

from app.routers.metrics import _attach_traffic_forecast, _month_elapsed_ratio


def test_month_elapsed_ratio_uses_utc_month():
    now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
    ratio = _month_elapsed_ratio(now)
    assert abs(ratio - (3.5 / 31)) < 1e-6


def test_month_elapsed_ratio_has_one_day_floor():
    now = datetime(2026, 12, 1, 0, 30, tzinfo=timezone.utc)
    ratio = _month_elapsed_ratio(now)
    assert abs(ratio - (1 / 31)) < 1e-6


def test_forecast_per_row_and_region_aggregate():
    rows = [
        {
            "region": "ap-northeast-1",
            "credential_id": 1,
            "account_label": "AWS01",
            "total_gb": 400.0,
            "instance_count": 2,
            "live_instance_count": 1,
            "free_gb": 3000.0,
            "projected_free_gb": 3034.63,
        },
        {
            "region": "ap-northeast-1",
            "credential_id": 2,
            "account_label": "AWS02",
            "total_gb": 600.0,
            "instance_count": 3,
            "live_instance_count": 3,
            "free_gb": 8000.0,
            "projected_free_gb": 8971.79,
        },
        {
            "region": "ap-southeast-1",
            "credential_id": 1,
            "account_label": "AWS01",
            "total_gb": 100.0,
            "instance_count": 1,
            "live_instance_count": None,
            "free_gb": 3072.0,
            "projected_free_gb": 3072.0,
        },
    ]

    forecast = _attach_traffic_forecast(rows, 0.5)

    assert rows[0]["projected_used_gb"] == 800.0
    assert rows[0]["projected_remaining_gb"] == 2234.63
    assert rows[1]["projected_used_gb"] == 1200.0
    assert rows[1]["projected_remaining_gb"] == 7771.79

    japan = next(item for item in forecast if item["region"] == "ap-northeast-1")
    assert japan["account_count"] == 2
    assert japan["instance_count"] == 5
    assert japan["live_instance_count"] == 4
    assert japan["projected_free_gb"] == 12006.42
    assert japan["total_gb"] == 1000.0
    assert japan["projected_used_gb"] == 2000.0
    assert japan["projected_remaining_gb"] == 10006.42

    singapore = next(item for item in forecast if item["region"] == "ap-southeast-1")
    assert singapore["projected_remaining_gb"] == 2872.0
