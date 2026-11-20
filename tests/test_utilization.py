"""
utilization_monitor.py's date math and rollup — no Clio or database calls.

The 2026 court-holiday expectations are the San Diego Superior Court's own
published closure notices (checked 2026-10-30), so a rule change that drifts
from what the court actually observed fails here.
"""

from datetime import date

import pytest

import utilization_monitor as um


def test_court_holidays_2026_match_published_closures():
    days = {d for d, _ in um.court_holidays(2026)}
    for confirmed in ["2026-01-19", "2026-02-12", "2026-02-16", "2026-03-31", "2026-05-25", "2026-06-19",
                      "2026-07-03", "2026-09-07", "2026-09-25", "2026-11-11"]:
        assert date.fromisoformat(confirmed) in days
    assert date(2026, 10, 12) not in days  # Columbus Day is not a court holiday
    assert len(days) == 14


def test_weekend_holidays_shift_and_new_years_can_land_in_prior_year():
    days = {d for d, _ in um.court_holidays(2027)}
    assert date(2027, 7, 5) in days       # July 4 on a Sunday -> Monday
    assert date(2027, 12, 24) in days     # Christmas on a Saturday -> Friday
    assert date(2027, 12, 31) in days     # Jan 1, 2028 is a Saturday
    assert date(2028, 1, 1) not in {d for d, _ in um.court_holidays(2028)}


@pytest.mark.parametrize("period, today, expected", [
    ("month", date(2026, 10, 30), (date(2026, 10, 1), date(2026, 10, 31))),
    ("last_month", date(2026, 1, 15), (date(2025, 12, 1), date(2025, 12, 31))),
    ("quarter", date(2026, 11, 2), (date(2026, 10, 1), date(2026, 12, 31))),
    ("quarter", date(2026, 5, 2), (date(2026, 4, 1), date(2026, 6, 30))),
    ("ytd", date(2026, 10, 30), (date(2026, 1, 1), date(2026, 10, 30))),
    ("last_year", date(2026, 10, 30), (date(2025, 1, 1), date(2025, 12, 31))),
])
def test_period_range(period, today, expected):
    assert um.period_range(period, today) == expected


def test_custom_range_must_be_ordered():
    with pytest.raises(ValueError):
        um.period_range("custom", date(2026, 10, 30), date(2026, 10, 5), date(2026, 10, 1))


def _holidays(*days, firm_open=()):
    return [{"day": d, "name": "x", "source": "court", "firm_open": int(d in firm_open)} for d in days]


def test_pace_counts_through_yesterday_and_skips_closures():
    entries = [
        {"date": "2026-10-01", "rounded_quantity_in_hours": 5.0, "total": 1000.0, "non_billable": False,
         "non_billable_total": None, "user": {"id": 1}},
        {"date": "2026-10-02", "rounded_quantity_in_hours": 1.0, "total": None, "non_billable": True,
         "non_billable_total": 200.0, "user": {"id": 1}},
        {"date": "2026-10-02", "rounded_quantity_in_hours": 9.0, "total": 9.0, "non_billable": False,
         "non_billable_total": None, "user": {"id": 99}},  # not a measured user
        {"date": "2026-10-02", "rounded_quantity_in_hours": 1.0, "total": 1.0, "non_billable": False,
         "non_billable_total": None, "user": None},
    ]
    # Oct 2026: 22 weekdays. Close one (10/5), open-override another (10/6).
    holidays = _holidays("2026-10-05", "2026-10-06", firm_open=("2026-10-06",))
    r = um.build_report(entries, {1: "A", 2: "B"}, holidays, date(2026, 10, 1), date(2026, 10, 31),
                        today=date(2026, 10, 8))
    assert r.working_days == 21
    assert r.elapsed_working_days == 4  # 10/1, 10/2, 10/6, 10/7 — today (10/8) not counted
    assert r.through == date(2026, 10, 7)
    a = r.staff[0]
    assert a.hours == 6.0 and a.earned == 1000.0 and a.non_billable_value == 200.0
    assert a.pace_target == 24.0 and a.full_target == 126.0
    assert a.pct_of_pace == pytest.approx(0.25)
    assert r.firm.pace_target == 48.0 and r.firm.hours == 6.0
    assert r.skipped_no_user == 1
    assert [c["day"] for c in r.closures] == ["2026-10-05"]

    billable_only = um.build_report(entries, {1: "A"}, holidays, date(2026, 10, 1), date(2026, 10, 31),
                                    today=date(2026, 10, 8), include_non_billable=False)
    assert billable_only.staff[0].hours == 5.0


def test_finished_period_pace_equals_full_target():
    r = um.build_report([], {1: "A"}, [], date(2026, 9, 1), date(2026, 9, 30), today=date(2026, 10, 30))
    assert r.staff[0].pace_target == r.staff[0].full_target == 22 * um.TARGET_HOURS_PER_DAY


def test_first_day_of_period_has_no_pace_yet():
    r = um.build_report([], {1: "A"}, [], date(2026, 11, 1), date(2026, 11, 30), today=date(2026, 11, 2))
    assert r.through is None and r.staff[0].pct_of_pace is None and r.staff[0].status == "none"
