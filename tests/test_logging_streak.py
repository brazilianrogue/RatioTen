"""Logging streak, and the under-logged-day rule in Plan Effectiveness."""
from datetime import date, timedelta

import scoring

TODAY = date(2026, 12, 20)   # a Sunday
DAYS = "Monday Tuesday Wednesday Thursday Friday Saturday Sunday".split()
SCHED = {d: {"start": "12:00", "end": "20:00"} for d in DAYS}


def ago(n):
    return TODAY - timedelta(days=n)


def streak(cals, schedule=SCHED):
    return scoring.calculate_logging_streak(cals, schedule, 1500, TODAY)


def test_today_in_progress_does_not_break_the_streak():
    s = streak({ago(1): 1500, ago(2): 1200, TODAY: 300})
    assert (s["days"], s["today_done"], s["needed"]) == (2, False, 900)


def test_week_runs_monday_to_sunday():
    sched = {**SCHED, "Friday": {"start": None, "end": None}}
    s = streak({ago(6): 1500, ago(1): 1500}, sched)   # TODAY is a Sunday
    assert s["week"] == ["done", "", "", "", "rest", "done", ""]
    assert s["today_idx"] == 6


def test_today_counts_once_it_reaches_80_percent():
    assert streak({ago(1): 1500, TODAY: 1200})["days"] == 2


def test_under_logged_or_missing_day_ends_it():
    assert streak({ago(1): 1500, ago(2): 1199, ago(3): 1500})["days"] == 1
    assert streak({ago(1): 1500, ago(3): 1500})["days"] == 1


def test_over_the_lid_still_counts():
    assert streak({ago(1): 3200, ago(2): 1500})["days"] == 2


def test_fasting_day_is_passed_over():
    sched = {**SCHED, "Friday": {"start": None, "end": None}}
    assert streak({ago(1): 1500, ago(3): 1500}, sched)["days"] == 2


def test_per_day_calorie_override_sets_the_bar():
    sched = {**SCHED, "Saturday": {**SCHED["Saturday"], "calorie_override": 1000}}
    assert streak({ago(1): 800, ago(2): 1500}, sched)["days"] == 2


class _WS:
    def __init__(self, v):
        self.v = v

    def get_all_values(self):
        return self.v

    def get_all_records(self):
        return self.v


class _SH:
    def __init__(self, food):
        self.sheet1 = _WS(food)

    def worksheet(self, name):
        return _WS([{"Date": str(ago(i)), "Weight": 210} for i in range(14)])


def day_points(cals, schedule=SCHED):
    """Calorie points for yesterday's total, with every other day on target."""
    rows = [["Date", "Item", "Calories", "Protein"]]
    rows += [[f"{ago(i)} 13:00:00", "a", 1500, 150] for i in range(2, 15)]
    if cals:
        rows.append([f"{ago(1)} 13:00:00", "a", cals, 150])
    _, _, drivers = scoring.calculate_plan_effectiveness(
        ago(1), _SH(rows), {"calories": 1500, "protein": 150}, schedule)
    return drivers["daily_breakdown"][ago(1)]["cal_pts"]


def test_under_logged_day_scores_like_a_blown_lid():
    assert day_points(1200) == 4
    assert day_points(1199) == day_points(2500) == day_points(0) == 0


def test_fasting_day_is_exempt():
    sched = {**SCHED, "Saturday": {"start": None, "end": None}}
    assert day_points(300, sched) == 4   # a blank fasting day is not scored at all
