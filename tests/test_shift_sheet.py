from app.shift_sheet import shift_values


def test_opening_exports_late_minutes_without_close():
    row = dict(date="2026-12-18", name="Кристина", receipt_time="10:17",
               late_type="heavy", closed_at="21:30", overtime_minutes=30, report_step="fridge")
    assert shift_values(row) == ["2026-12-18", "Кристина", "10:17", 17, "", "Тип 2", ""]


def test_finished_report_exports_close_and_overtime():
    row = dict(date="2026-12-18", name="Аня", receipt_time="10:05",
               late_type=None, closed_at="21:30", overtime_minutes=30, report_step="done")
    assert shift_values(row) == ["2026-12-18", "Аня", "10:05", 0, "21:30", "Нет", 30]
