from unittest.mock import AsyncMock

import pytest

from app import lateness, shift_sheet


@pytest.mark.parametrize(("categories", "expected"), [
    (["light", "light", None, "light", "light", None, "light", None, "light", "light"],
     [0, 0, 0, 0, 1500, 0, 0, 0, 5000, 0]),
    (["heavy", "heavy", None, "heavy", "heavy", None, "heavy"],
     [0, 0, 0, 0, 3000, 0, 0]),
    (["light", "heavy", "light", "heavy"], [0, 0, 1500, 1500]),
    (["heavy", None, "heavy", "heavy", "heavy"], [0, 0, 0, 0, 3000]),
    (["heavy", None, "light", "light", "heavy"], [0, 0, 0, 0, 1500]),
    (["light", "light", "light", "light"], [0, 0, 1500, 1500]),
])
def test_thresholds(categories, expected):
    days = [f"2026-12-{day:02d}" for day in range(1, len(categories) * 2, 2)]
    result = lateness.calculate(days, dict(zip(days, categories)))
    assert [result["events"].get(day, {}).get("fine_rub", 0) for day in days] == expected
    assert result["fine_rub"] == sum(expected)


def test_one_count_per_work_block_for_streak_and_off_duty_ignored():
    result = lateness.calculate(
        ["2026-12-01", "2026-12-02", "2026-12-05", "2026-12-08"],
        dict.fromkeys(["2026-12-01", "2026-12-02", "2026-12-04",
                       "2026-12-05", "2026-12-08"], "light"),
    )
    assert result["light_count"] == 4
    assert result["streak_count"] == 3
    assert result["events"]["2026-12-08"]["fine_rub"] == 1500
    assert "2026-12-04" not in result["events"]


@pytest.mark.asyncio
async def test_monthly_reset_and_receipt_required(monkeypatch):
    employee = {"id": 5, "name": "Кристина"}
    schedule = AsyncMock(return_value={"2027-01-01": [employee], "2027-01-02": [employee]})
    monkeypatch.setattr(lateness.db, "roster_for_range", schedule)
    monkeypatch.setattr(lateness.db, "get_month_shifts", AsyncMock(return_value=[
        {"date": "2026-12-31", "late_type": "heavy", "open_receipt_photo": "file"},
        {"date": "2027-01-01", "late_type": "heavy", "open_receipt_photo": "file"},
        {"date": "2027-01-02", "late_type": "heavy", "open_receipt_photo": None},
    ]))
    result = await lateness.monthly(employee, "2027-01", through="2027-01-02")
    assert result["heavy_count"] == result["streak_count"] == 1
    assert result["fine_rub"] == 0
    assert schedule.await_args.args[0].isoformat() == "2027-01-01"


def test_warning_without_google_credentials(monkeypatch, caplog):
    monkeypatch.delenv("REN_GOOGLE_OAUTH_JSON", raising=False)
    monkeypatch.delenv("REN_SHIFT_SHEETS_OAUTH_JSON", raising=False)
    shift_sheet.warn_missing_google_access()
    assert "Google roster access is not configured" in caplog.text
    assert "Google shift journal access is not configured" in caplog.text
    caplog.clear()
    monkeypatch.setenv("REN_GOOGLE_OAUTH_JSON", "{}")
    shift_sheet.warn_missing_google_access()
    assert not caplog.records
