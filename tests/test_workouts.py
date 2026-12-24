from datetime import datetime, timedelta

import pytest

import workouts as w
from constants import WORKOUT_HEADERS

NOW = datetime(2026, 10, 2, 18, 0, 0)


def sheet(rows):
    """Build get_all_values()-style data from (ts, session, entry, exercise, raw, wt, reps, dur, sets)."""
    return [WORKOUT_HEADERS] + [[str(c) for c in r] for r in rows]


def ts(days_ago=0, hour=7, minute=0):
    return (NOW - timedelta(days=days_ago)).replace(hour=hour, minute=minute).strftime(w.TS_FMT)


# ---------------------------------------------------------------------------
# alias_key
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw,key", [
    ("lat pulldowns, 100 x 8 x 3", "lat pulldowns"),
    ("Lat Pulldowns 100x8x3", "lat pulldowns"),
    ("pushups 80", "pushups"),
    ("floor pushups 20 x 4", "floor pushups"),
    ("dead hang 40s, 35s, 30s", "dead hang"),
    ("plank 2 min", "plank"),
    ("face pulls 3 sets of 12 at 40", "face pulls"),
    ("Push-up", "push-up"),
    ("incline DB press 50×10", "incline db press"),
])
def test_alias_key(raw, key):
    assert w.alias_key(raw) == key


# ---------------------------------------------------------------------------
# Sets
# ---------------------------------------------------------------------------

def test_expand_sets_count_and_validation():
    sets = [{"weight": 100, "reps": 8, "count": 3}, {"duration_sec": 40},
            {"weight": 50, "reps": 10, "duration_sec": 30}, {"weight": 0, "reps": 12}]
    assert w.expand_sets(sets) == [
        (100.0, 8, None), (100.0, 8, None), (100.0, 8, None),
        (None, None, 40),
        (50.0, 10, None),  # reps win over duration
        (0.0, 12, None),   # explicit 0 kept (0 assist); written blank unless assisted
    ]


def test_expand_sets_rejects_weight_without_reps():
    # "assisted dips 50/45/50" with no reps must never be silently dropped
    with pytest.raises(w.IncompleteSetError):
        w.expand_sets([{"weight": -50}, {"weight": -45}, {"weight": -50}])


def test_assisted_per_set_weights():
    # "assisted dips 50x8/45x8/50x6" → three sets with negative assistance
    sets = [{"weight": -50, "reps": 8}, {"weight": -45, "reps": 8}, {"weight": -50, "reps": 6}]
    assert w.collapse_sets(w.expand_sets(sets)) == [
        (-50.0, 8, None, 1), (-45.0, 8, None, 1), (-50.0, 6, None, 1)]


def test_collapse_identical_sets_into_one_row():
    assert w.collapse_sets([(100, 8, None)] * 3) == [(100, 8, None, 3)]


def test_collapse_mixed_sets_into_runs():
    exp = [(100, 8, None), (100, 8, None), (110, 6, None), (100, 8, None)]
    assert w.collapse_sets(exp) == [(100, 8, None, 2), (110, 6, None, 1), (100, 8, None, 1)]


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------

def test_session_reused_within_gap():
    last = NOW - timedelta(hours=2, minutes=59)
    assert w.assign_session(last, "S-1", NOW) == "S-1"


def test_session_new_after_gap():
    last = NOW - timedelta(hours=3, minutes=1)
    assert w.assign_session(last, "S-1", NOW) == "S-20261002-1800"


def test_session_new_when_no_history():
    assert w.assign_session(None, "", NOW) == "S-20261002-1800"


# ---------------------------------------------------------------------------
# Directive parsing
# ---------------------------------------------------------------------------

def test_parse_fenced_directive():
    raw = ('Logged! Up 10 lb 💪\n```json\n{"workout_action": "log", "entries": '
           '[{"exercise": "Lat Pulldown", "raw": "lat pulldowns", '
           '"sets": [{"weight": 100, "reps": 8, "count": 3}]}]}\n```')
    d = w.parse_workout_directive(raw)
    assert d["action"] == "log"
    assert d["entries"][0]["exercise"] == "Lat Pulldown"
    assert len(d["entries"][0]["sets"]) == 3


def test_parse_ignores_reservation_and_meal_blocks():
    raw = '```json\n[{"item": "Eggs", "calories": 140}]\n```\n```json\n{"reservation_action": "set"}\n```'
    assert w.parse_workout_directive(raw) is None


def test_parse_delete_last_needs_no_entries():
    d = w.parse_workout_directive('Done.\n```json\n{"workout_action": "delete_last", "entries": []}\n```')
    assert d == {"action": "delete_last", "entries": []}


def test_parse_reports_errors_instead_of_silently_failing():
    assert "error" in w.parse_workout_directive('```json\n{"workout_action": "nuke"}\n```')
    assert "error" in w.parse_workout_directive('```json\n{"workout_action": "log", "entries": []}\n```')
    missing_reps = ('```json\n{"workout_action": "log", "entries": [{"exercise": "Assisted Dip", '
                    '"raw": "assisted dips", "sets": [{"weight": -50}, {"weight": -45}]}]}\n```')
    assert "reps" in w.parse_workout_directive(missing_reps)["error"]
    assert "error" in w.parse_workout_directive('```json\n{"workout_action": "log", "entries": [\n```')
    assert w.parse_workout_directive("Just chatting, no JSON here.") is None


def test_parse_unfenced_single_line():
    raw = 'Nice.\n{"workout_action": "log", "entries": [{"exercise": "Dead Hang", "raw": "dead hang", "sets": [{"duration_sec": 40}]}]}'
    d = w.parse_workout_directive(raw)
    assert d["entries"][0]["sets"] == [(None, None, 40)]


# ---------------------------------------------------------------------------
# Canonical resolution
# ---------------------------------------------------------------------------

def test_alias_table_overrides_model_at_write_time():
    aliases = {"floor pushups": "Push-up"}
    assert w.resolve_canonical("floor pushups", "Floor Push-up", aliases) == "Push-up"
    assert w.resolve_canonical("face pulls", "Face Pull", aliases) == "Face Pull"


def test_build_rows_and_new_aliases():
    entries = [{"exercise": "Lat Pulldown", "raw": "lat pulldowns",
                "sets": [(100.0, 8, None)] * 2 + [(102.5, 6, None)]}]
    rows, summary = w.build_rows(entries, {}, "2026-10-02 18:00:00", "S-x", "E-x")
    assert rows == [
        ["2026-10-02 18:00:00", "S-x", "E-x", "Lat Pulldown", "lat pulldowns", 100, 8, "", 2],
        ["2026-10-02 18:00:00", "S-x", "E-x", "Lat Pulldown", "lat pulldowns", 102.5, 6, "", 1],
    ]
    assert w.new_alias_rows(summary, {}, "2026-10-02") == [
        ["lat pulldowns", "Lat Pulldown", "2026-10-02"],
        ["lat pulldown", "Lat Pulldown", "2026-10-02"],
    ]
    # Nothing new once both keys are known
    known = {"lat pulldowns": "Lat Pulldown", "lat pulldown": "Lat Pulldown"}
    assert w.new_alias_rows(summary, known, "2026-10-02") == []


def test_read_time_resolution_regroups_history():
    values = sheet([
        (ts(5), "S-a", "E-1", "Cable Pulldown", "cable pulldown", 90, 8, "", 3),
        (ts(2), "S-b", "E-2", "Lat Pulldown", "lat pulldowns", 100, 8, "", 3),
    ])
    rows = w.parse_rows(values)
    # Before remap: two separate exercises
    assert set(w.exercise_stats(rows, {}, NOW)) == {"Cable Pulldown", "Lat Pulldown"}
    # User re-points the alias in the sheet → history merges
    aliases = {"cable pulldown": "Lat Pulldown"}
    stats = w.exercise_stats(rows, aliases, NOW)
    assert set(stats) == {"Lat Pulldown"}
    assert stats["Lat Pulldown"]["sessions"] == 2


# ---------------------------------------------------------------------------
# Stats
# ---------------------------------------------------------------------------

def pulldown_history():
    return w.parse_rows(sheet([
        (ts(20), "S-1", "E-1", "Lat Pulldown", "lat pulldowns", 80, 10, "", 3),
        (ts(14), "S-2", "E-2", "Lat Pulldown", "lat pulldowns", 90, 8, "", 3),
        (ts(7), "S-3", "E-3", "Lat Pulldown", "lat pulldowns", 100, 8, "", 2),
        (ts(7, minute=5), "S-3", "E-4", "Lat Pulldown", "lat pulldowns", 120, 4, "", 1),
        (ts(2), "S-4", "E-5", "Lat Pulldown", "lat pulldowns", 100, 8, "", 3),
    ]))


def test_working_weight_is_avg_top_set_last_3_sessions():
    s = w.exercise_stats(pulldown_history(), {}, NOW)["Lat Pulldown"]
    # top sets: 80, 90, 120, 100 → last 3 = 90, 120, 100
    assert s["working"] == pytest.approx((90 + 120 + 100) / 3)


def test_pr_and_last_session():
    s = w.exercise_stats(pulldown_history(), {}, NOW)["Lat Pulldown"]
    assert s["pr"] == "120×4"
    assert s["pr_date"] == "2026-09-25"
    assert s["last_date"] == "2026-09-30"
    assert s["last_sets"] == "100×8 ×3"
    assert s["today_sets"] is None


def test_current_session_excluded_from_last():
    rows = pulldown_history() + w.parse_rows(sheet([
        (NOW.replace(hour=17, minute=30).strftime(w.TS_FMT), "S-5", "E-6",
         "Lat Pulldown", "lat pulldowns", 110, 8, "", 1),
    ]))
    s = w.exercise_stats(rows, {}, NOW)["Lat Pulldown"]
    assert s["last_date"] == "2026-09-30"      # still the prior session
    assert s["today_sets"] == "110×8"


def test_weight_tie_broken_by_reps():
    rows = w.parse_rows(sheet([
        (ts(1), "S-1", "E-1", "Squat", "squat", 185, 5, "", 1),
        (ts(1, minute=5), "S-1", "E-2", "Squat", "squat", 185, 7, "", 1),
    ]))
    assert w.exercise_stats(rows, {}, NOW)["Squat"]["pr"] == "185×7"


def test_unweighted_top_set_in_weighted_exercise_does_not_crash():
    # Assisted dips (negative weight) plus one unassisted set: the unassisted
    # set ranks as the top set but has no weight (crashed /api/chat, Dec 7).
    rows = w.parse_rows(sheet([
        (ts(2), "S-1", "E-1", "Dip", "assisted dips", -50, 8, "", 3),
        (ts(1), "S-2", "E-2", "Dip", "dips", "", 6, "", 1),
    ]))
    stats = w.exercise_stats(rows, {}, NOW)
    assert stats["Dip"]["kind"] == "weighted"
    assert stats["Dip"]["pr"] == "6 reps"
    w.build_snapshot(rows, {}, NOW)


def test_bodyweight_and_timed_have_no_working_weight():
    rows = w.parse_rows(sheet([
        (ts(3), "S-1", "E-1", "Push-up", "pushups", "", 20, "", 4),
        (ts(1), "S-2", "E-2", "Push-up", "floor pushups", "", 25, "", 1),
        (ts(1, minute=10), "S-2", "E-3", "Dead Hang", "dead hang", "", "", 40, 1),
        (ts(1, minute=11), "S-2", "E-3", "Dead Hang", "dead hang", "", "", 45, 1),
    ]))
    stats = w.exercise_stats(rows, {"floor pushups": "Push-up", "pushups": "Push-up"}, NOW)
    assert stats["Push-up"]["kind"] == "bodyweight"
    assert stats["Push-up"]["working"] is None
    assert stats["Push-up"]["pr"] == "25 reps"
    assert stats["Dead Hang"]["kind"] == "timed"
    assert stats["Dead Hang"]["pr"] == "45s"
    assert stats["Dead Hang"]["last_sets"] == "40s, 45s"


def test_snapshot_contents():
    rows = pulldown_history()
    snap = w.build_snapshot(rows, {"lat pulldowns": "Lat Pulldown", "pulldown": "Lat Pulldown"}, NOW)
    assert "Lat Pulldown [aliases: lat pulldowns, pulldown]" in snap
    assert "working weight 103.3 lb" in snap
    assert "PR 120×4 (2026-09-25)" in snap
    assert "last session 2026-09-30: 100×8 ×3 (top 100×8)" in snap


def test_assisted_stats_less_assistance_is_better():
    rows = w.parse_rows(sheet([
        (ts(14), "S-1", "E-1", "Assisted Dip", "assisted dips", -60, 8, "", 3),
        (ts(7), "S-2", "E-2", "Assisted Dip", "assisted dips", -50, 8, "", 1),
        (ts(7, minute=3), "S-2", "E-2", "Assisted Dip", "assisted dips", -45, 8, "", 1),
        (ts(7, minute=6), "S-2", "E-2", "Assisted Dip", "assisted dips", -50, 6, "", 1),
        (ts(2), "S-3", "E-3", "Assisted Dip", "assisted dips", -55, 8, "", 3),
    ]))
    s = w.exercise_stats(rows, {}, NOW)["Assisted Dip"]
    assert s["assisted"] is True
    assert s["pr"] == "-45×8"                                    # least assistance
    assert s["working"] == pytest.approx((-60 - 45 - 55) / 3)    # top sets: -60, -45, -55
    snap = w.build_snapshot(rows, {}, NOW)
    assert "Assisted Dip (assisted: negative weight = lb of assistance" in snap
    assert "last session 2026-09-30: -55×8 ×3" in snap


def test_snapshot_empty():
    assert "No exercises logged yet" in w.build_snapshot([], {}, NOW)


# ---------------------------------------------------------------------------
# Session summary (Log-screen card)
# ---------------------------------------------------------------------------

def today_at(h, m=0):
    return NOW.replace(hour=h, minute=m).strftime(w.TS_FMT)


def summary_rows():
    # NOW is 18:00.  Prior sessions: 100×8 (d-9) and 100×8 (d-2).  Today: PR 110×6.
    return w.parse_rows(sheet([
        (ts(9), "S-1", "E-1", "Lat Pulldown", "lat pulldowns", 100, 8, "", 3),
        (ts(2), "S-2", "E-2", "Lat Pulldown", "lat pulldowns", 100, 8, "", 3),
        (ts(2, minute=30), "S-2", "E-3", "Assisted Dip", "assisted dips", -55, 8, "", 3),
        (today_at(17, 0), "S-3", "E-4", "Lat Pulldown", "lat pulldowns", 100, 8, "", 2),
        (today_at(17, 10), "S-3", "E-4", "Lat Pulldown", "lat pulldowns", 110, 6, "", 1),
        (today_at(17, 20), "S-3", "E-5", "Assisted Dip", "assisted dips", -50, 8, "", 1),
        (today_at(17, 21), "S-3", "E-5", "Assisted Dip", "assisted dips", -45, 8, "", 1),
        (today_at(17, 30), "S-3", "E-6", "Dead Hang", "dead hang", "", "", 40, 1),
    ]))


def test_session_summary_none_when_nothing_today():
    rows = w.parse_rows(sheet([(ts(2), "S-2", "E-2", "Lat Pulldown", "lat pulldowns", 100, 8, "", 3)]))
    assert w.session_summary(rows, {}, NOW) is None
    assert w.session_summary([], {}, NOW) is None


def test_session_summary_live_card():
    s = w.session_summary(summary_rows(), {}, NOW)
    assert s["session"] == "S-3" and s["live"] is True        # last set 17:30, now 18:00
    assert s["started"] == "17:00" and s["last_set"] == "17:30"
    assert s["elapsed_min"] == 60                              # live: start → now
    assert (s["n_exercises"], s["n_sets"]) == (3, 6)
    names = [e["name"] for e in s["exercises"]]
    assert names == ["Lat Pulldown", "Assisted Dip", "Dead Hang"]   # order of first set


def test_session_summary_pr_and_delta():
    ex = {e["name"]: e for e in w.session_summary(summary_rows(), {}, NOW)["exercises"]}
    lat = ex["Lat Pulldown"]
    assert lat["pr"] is True
    assert lat["delta"] == {"text": "▲ 10 lb", "tone": "ok"}
    assert lat["sets"] == [{"label": "100×8", "count": 2, "pr": False},
                           {"label": "110×6", "count": 1, "pr": True}]


def test_session_summary_assisted_less_assistance_is_improvement():
    dip = {e["name"]: e for e in w.session_summary(summary_rows(), {}, NOW)["exercises"]}["Assisted Dip"]
    assert dip["assisted"] is True and dip["pr"] is True
    # top set -45 (least assistance today) vs -55 last time: 10 lb less assistance
    assert dip["delta"] == {"text": "▼ 10 lb assist", "tone": "ok"}
    assert [s["label"] for s in dip["sets"]] == ["50 assist ×8", "45 assist ×8"]


def test_session_summary_new_exercise_has_no_pr():
    hang = {e["name"]: e for e in w.session_summary(summary_rows(), {}, NOW)["exercises"]}["Dead Hang"]
    assert hang["pr"] is False
    assert hang["delta"] == {"text": "New", "tone": "new"}
    assert hang["sets"][0]["label"] == "40s"


def test_session_summary_ended_after_live_window():
    later = NOW + timedelta(minutes=50)                         # 18:50, last set 17:30 → 80 min ago
    s = w.session_summary(summary_rows(), {}, later)
    assert s["live"] is False
    assert s["elapsed_min"] == 30                               # frozen: start → last set


def test_session_summary_same_and_lower_deltas():
    rows = w.parse_rows(sheet([
        (ts(3), "S-1", "E-1", "Squat", "squat", 185, 5, "", 1),
        (ts(3, minute=5), "S-1", "E-1", "Push-up", "pushups", "", 20, "", 1),
        (today_at(17), "S-2", "E-2", "Squat", "squat", 185, 5, "", 1),
        (today_at(17, 5), "S-2", "E-2", "Push-up", "pushups", "", 15, "", 1),
    ]))
    ex = {e["name"]: e for e in w.session_summary(rows, {}, NOW)["exercises"]}
    assert ex["Squat"]["delta"] == {"text": "= last", "tone": "flat"}
    assert ex["Squat"]["pr"] is False                           # equal, not beaten
    assert ex["Push-up"]["delta"] == {"text": "▼ 5 reps", "tone": "down"}


def test_session_summary_groups_by_alias():
    rows = w.parse_rows(sheet([
        (ts(3), "S-1", "E-1", "Cable Pulldown", "cable pulldown", 90, 8, "", 1),
        (today_at(17), "S-2", "E-2", "Lat Pulldown", "lat pulldowns", 100, 8, "", 1),
    ]))
    aliases = {"cable pulldown": "Lat Pulldown", "lat pulldowns": "Lat Pulldown"}
    ex = w.session_summary(rows, aliases, NOW)["exercises"][0]
    assert ex["delta"] == {"text": "▲ 10 lb", "tone": "ok"}    # compared against the aliased history


def test_session_markers():
    m = w.session_markers(summary_rows(), {}, NOW)
    assert len(m) == 1 and m[0]["title"] == "Training: Lat Pulldown, Assisted Dip, Dead Hang"
    assert m[0]["ts"] == datetime(2026, 10, 2, 17, 0)


# ---------------------------------------------------------------------------
# Train tab: summary, detail, rename
# ---------------------------------------------------------------------------

def train_rows():
    # NOW = Fri 2026-10-02 18:00.  Week starts Mon 09-28.
    return w.parse_rows(sheet([
        (ts(30), "S-0", "E-0", "Lat Pulldown", "lat pulldowns", 80, 10, "", 3),
        (ts(9), "S-1", "E-1", "Lat Pulldown", "lat pulldowns", 100, 8, "", 3),
        (ts(2), "S-2", "E-2", "Lat Pulldown", "lat pulldowns", 100, 8, "", 3),          # Wed 09-30
        (ts(2, minute=20), "S-2", "E-3", "Assisted Dip", "assisted dips", -55, 8, "", 3),
        (ts(2, minute=30), "S-2", "E-4", "Dead Hang", "dead hang", "", "", 40, 1),
        (today_at(17, 0), "S-3", "E-5", "Lat Pulldown", "lat pulldowns", 110, 6, "", 1),  # Fri 10-02
        (today_at(17, 10), "S-3", "E-6", "Assisted Dip", "assisted dips", -45, 8, "", 1),
        (ts(10), "S-9", "E-9", "Push-up", "pushups", "", 20, "", 4),                       # last week
    ]))


def test_train_week_strip():
    s = w.train_summary(train_rows(), {}, NOW)
    wk = s["week"]
    assert s["today"] == "2026-10-02"
    assert wk["sessions"] == 2 and wk["today_idx"] == 4          # Wed + Fri sessions
    assert wk["days"] == [False, False, True, False, True, False, False]
    assert wk["last_week"] == 2                                    # Sep 22 push-ups + Sep 23 pulldowns


def test_train_exercise_cards():
    ex = {e["name"]: e for e in w.train_summary(train_rows(), {}, NOW)["exercises"]}
    lat = ex["Lat Pulldown"]
    assert lat["big"] == {"value": "103.3", "unit": "lb working"}   # tops 100, 100, 110 (last 3 sessions)
    assert lat["pr"] == "110×6" and lat["pr_date"] == "2026-10-02"
    assert lat["last"] == "110×6" and lat["spark"] == [80, 100, 100, 110]
    dip = ex["Assisted Dip"]
    assert dip["assisted"] is True and dip["big"] == {"value": "50", "unit": "lb assist"}
    assert dip["pr"] == "45 assist ×8" and dip["spark"] == [-55, -45]    # up = less assistance
    assert ex["Dead Hang"]["big"] == {"value": "40s", "unit": "best"}
    assert ex["Push-up"]["big"] == {"value": "20", "unit": "reps best"}


def test_train_exercise_order_is_most_recent_first():
    names = [e["name"] for e in w.train_summary(train_rows(), {}, NOW)["exercises"]]
    assert names[:2] == ["Assisted Dip", "Lat Pulldown"]            # 17:10 then 17:00 today
    assert names[-1] == "Push-up"


def test_exercise_detail_series_history_and_pr_flags():
    d = w.exercise_detail(train_rows(), {"lat pulldowns": "Lat Pulldown", "pulldown": "Lat Pulldown"},
                          "Lat Pulldown", NOW)
    assert d["n_sessions"] == 4 and d["first_date"] == "2026-09-02"
    assert [p["value"] for p in d["series"]] == [80, 100, 100, 110]
    assert [p["pr"] for p in d["series"]] == [False, True, False, True]
    assert d["history"][0]["date"] == "2026-10-02" and d["history"][0]["pr"] is True
    assert d["history"][0]["sets"] == [{"label": "110×6", "count": 1, "pr": True}]
    assert d["history"][1]["sets"] == [{"label": "100×8", "count": 3, "pr": False}]
    assert d["aliases"] == ["lat pulldowns", "pulldown"]
    assert "Assisted Dip" in d["exercises"]
    assert d["working"] == pytest.approx((100 + 100 + 110) / 3)


def test_exercise_detail_unknown_and_alias_only():
    assert w.exercise_detail(train_rows(), {}, "Nope", NOW) is None
    d = w.exercise_detail([], {"face pulls": "Face Pull"}, "Face Pull", NOW)   # aliased, no sets yet
    assert d["n_sessions"] == 0 and d["series"] == [] and d["aliases"] == ["face pulls"]


def test_rename_keys_cover_aliases_rows_and_new_name():
    rows = w.parse_rows(sheet([
        (ts(3), "S-1", "E-1", "Lat Pulldown", "lat pulldowns", 100, 8, "", 3),
        (ts(2), "S-2", "E-2", "Lat Pulldown", "wide pulldown", 90, 8, "", 3),   # no alias line for this one
    ]))
    aliases = {"lat pulldowns": "Lat Pulldown", "pulldown": "Lat Pulldown", "squat": "Squat"}
    pairs = w.rename_keys(rows, aliases, "Lat Pulldown", "Wide Pulldown")
    assert pairs == {"lat pulldowns": "Wide Pulldown", "pulldown": "Wide Pulldown",
                     "wide pulldown": "Wide Pulldown", "lat pulldown": "Wide Pulldown"}


# ---------------------------------------------------------------------------
# Repeat guard (Oct 12 incident: coach re-sent a whole saved session twice)
# ---------------------------------------------------------------------------

def oct12_session():
    """The 12 real rows from the incident (14 sets, 4 exercises)."""
    day = "2026-10-12"
    return w.parse_rows(sheet([
        (f"{day} 11:43:15", "S-1", "E-1", "Assisted Dip", "assisted dip", -35, 12, "", 1),
        (f"{day} 11:43:15", "S-1", "E-1", "Assisted Dip", "assisted dip", -30, 12, "", 1),
        (f"{day} 11:43:15", "S-1", "E-1", "Assisted Dip", "assisted dip", -25, 10, "", 1),
        (f"{day} 11:43:15", "S-1", "E-1", "Assisted Dip", "assisted dip", -20, 8, "", 1),
        (f"{day} 11:53:43", "S-1", "E-2", "Overhead Shoulder Press", "overhead shoulder press", 60, 10, "", 1),
        (f"{day} 11:53:43", "S-1", "E-2", "Overhead Shoulder Press", "overhead shoulder press", 90, 10, "", 1),
        (f"{day} 11:53:43", "S-1", "E-2", "Overhead Shoulder Press", "overhead shoulder press", 110, 8, "", 1),
        (f"{day} 12:04:38", "S-1", "E-3", "Plate Decline Press", "decline press", 120, 8, "", 2),
        (f"{day} 12:04:38", "S-1", "E-3", "Plate Decline Press", "decline press", 110, 7, "", 1),
        (f"{day} 12:13:23", "S-1", "E-4", "Lat Raise Machine", "lat raise selector machine", 60, 10, "", 1),
        (f"{day} 12:13:23", "S-1", "E-4", "Lat Raise Machine", "lat raise selector machine", 80, 10, "", 1),
        (f"{day} 12:13:23", "S-1", "E-4", "Lat Raise Machine", "lat raise selector machine", 100, 12, "", 2),
    ]))


def entry(exercise, raw, *sets):
    return {"exercise": exercise, "raw": raw, "sets": w.expand_sets([dict(weight=a, reps=b, duration_sec=c) for a, b, c in sets])}


def incident_resend():
    return [
        entry("Assisted Dip", "assisted dip", (-35, 12, None), (-30, 12, None), (-25, 10, None), (-20, 8, None)),
        entry("Overhead Shoulder Press", "overhead shoulder press", (60, 10, None), (90, 10, None), (110, 8, None)),
        entry("Plate Decline Press", "decline press", (120, 8, None), (120, 8, None), (110, 7, None)),
        entry("Lat Raise Machine", "lat raise selector machine", (60, 10, None), (80, 10, None), (100, 12, None), (100, 12, None)),
    ]


@pytest.mark.parametrize("msg", ["Lets make sure to track that one separately", "End workout", "", "thanks!"])
def test_resent_session_without_new_numbers_is_dropped(msg):
    kept, skipped = w.split_repeats(incident_resend(), oct12_session(), {}, msg)
    assert kept == []
    assert skipped == ["Assisted Dip", "Overhead Shoulder Press", "Plate Decline Press", "Lat Raise Machine"]


def test_only_the_new_set_survives_when_coach_resends_old_ones_too():
    resend = [entry("Assisted Dip", "assisted dip", (-35, 12, None), (-30, 12, None), (-25, 10, None),
                    (-20, 8, None), (-15, 8, None))]
    kept, skipped = w.split_repeats(resend, oct12_session(), {}, "assisted dip 15 x 8")
    assert [e["sets"] for e in kept] == [[(-15.0, 8, None)]]
    assert skipped == ["Assisted Dip"]


def test_deliberate_repeat_the_user_typed_is_kept():
    resend = [entry("Plate Decline Press", "decline press", (120, 8, None), (120, 8, None), (110, 7, None))]
    kept, skipped = w.split_repeats(resend, oct12_session(), {}, "decline press again 120 x 8, 120 x 8, 110 x 7")
    assert kept == resend and skipped == []


def test_new_exercise_and_new_weights_never_blocked():
    new = [entry("Face Pull", "face pull", (40, 15, None)),
           entry("Plate Decline Press", "decline press", (130, 5, None))]
    kept, skipped = w.split_repeats(new, oct12_session(), {}, "")
    assert kept == new and skipped == []


def test_minutes_cover_seconds_for_timed_repeats():
    rows = w.parse_rows(sheet([(today_at(17), "S-3", "E-1", "Plank", "plank", "", "", 120, 1)]))
    again = [entry("Plank", "plank", (None, None, 120))]
    assert w.split_repeats(again, rows, {}, "plank 2 min")[0] == again          # "2 min" states 120 s
    assert w.split_repeats(again, rows, {}, "plank")[0] == []                    # nothing stated -> repeat


def test_repeat_check_follows_aliases():
    rows = w.parse_rows(sheet([(today_at(17), "S-3", "E-1", "Cable Pulldown", "cable pulldown", 80, 10, "", 1)]))
    aliases = {"cable pulldown": "Lat Pulldown"}      # alias table maps the phrase to another exercise
    again = [entry("Cable Pulldown", "cable pulldown", (80, 10, None))]
    assert w.split_repeats(again, rows, aliases, "")[0] == []


@pytest.mark.parametrize("text", ["End workout", "end the workout", "ending my workout", "stop training",
                                  "Done with my workout", "workout's over", "leaving the gym"])
def test_end_of_workout_phrases(text):
    assert w.workout_over_signal(text)
    assert w.is_workout_turn(text, set(), "workout", RECENT, NOW) is False


def test_end_of_workout_does_not_swallow_real_logs():
    assert not w.workout_over_signal("lat pulldowns 100 x 8 x 3")
    assert not w.workout_over_signal("endurance run")


def test_has_digits():
    assert w.has_digits("100 x 8") and not w.has_digits("End workout")


# ---------------------------------------------------------------------------
# Calories burned
# ---------------------------------------------------------------------------

def test_calories_real_oct12_session():
    rows = oct12_session()
    e = w.estimate_calories(rows, rows, {}, 212)
    assert 130 <= e["kcal"] <= 250                         # plausible for ~37 min of lifting at 212 lb
    assert e["low"] < e["kcal"] < e["high"]
    assert (e["n_exercises"], e["n_sets"], e["minutes"]) == (4, 14, 37)
    assert e["assumed_bodyweight"] is False and e["bodyweight_lb"] == 212
    assert abs(sum(x["kcal"] for x in e["by_exercise"]) - e["kcal"]) <= 10   # per-lift split adds up (5-kcal rounding)
    assert e["by_exercise"][0]["kcal"] >= e["by_exercise"][-1]["kcal"]       # sorted biggest first


def test_calories_scale_with_bodyweight():
    rows = oct12_session()
    light = w.estimate_calories(rows, rows, {}, 150)["kcal"]
    heavy = w.estimate_calories(rows, rows, {}, 250)["kcal"]
    assert heavy > light


def test_calories_assumed_bodyweight_when_none():
    rows = oct12_session()
    e = w.estimate_calories(rows, rows, {}, None)
    assert e["assumed_bodyweight"] is True and e["bodyweight_lb"] == w.DEFAULT_BODYWEIGHT_LB
    assert "assumed 175 lb" in w.format_burn(e)


def test_calories_heavier_relative_load_burns_more():
    # Same sets/reps/time; the only difference is how heavy the lift is vs the lifter's own best.
    history = w.parse_rows(sheet([(ts(10), "S-0", "E-0", "Squat", "squat", 200, 5, "", 1)]))
    def session(weight):
        return w.parse_rows(sheet([(today_at(17), "S-1", "E-1", "Squat", "squat", weight, 5, "", 4)]))
    heavy_rows, light_rows = session(190), session(80)
    heavy = w.estimate_calories(heavy_rows, history + heavy_rows, {}, 180)["kcal"]
    light = w.estimate_calories(light_rows, history + light_rows, {}, 180)["kcal"]
    assert heavy > light


def test_calories_time_between_exercises_counts_as_light_activity():
    def session(gap_min):
        return w.parse_rows(sheet([
            (today_at(16, 0), "S-1", "E-1", "Squat", "squat", 135, 8, "", 3),
            (today_at(16, gap_min), "S-1", "E-2", "Bench Press", "bench", 115, 8, "", 3),
        ]))
    tight, spread = session(10), session(50)
    k_tight = w.estimate_calories(tight, tight, {}, 180)
    k_spread = w.estimate_calories(spread, spread, {}, 180)
    assert k_spread["minutes"] > k_tight["minutes"] and k_spread["kcal"] > k_tight["kcal"]


def test_calories_single_entry_duration_is_its_own_set_time():
    rows = w.parse_rows(sheet([(today_at(17), "S-1", "E-1", "Dead Hang", "dead hang", "", "", 40, 3)]))
    e = w.estimate_calories(rows, rows, {}, 180)
    assert e["minutes"] == 5                                # 3 holds x (40 s hold + 60 s rest) = 300 s
    assert e["kcal"] > 0


def test_calories_assisted_and_bodyweight_and_timed_all_count():
    rows = w.parse_rows(sheet([
        (today_at(17, 0), "S-1", "E-1", "Assisted Dip", "assisted dips", -35, 12, "", 3),
        (today_at(17, 6), "S-1", "E-2", "Push-up", "pushups", "", 20, "", 3),
        (today_at(17, 12), "S-1", "E-3", "Dead Hang", "dead hang", "", "", 40, 2),
    ]))
    e = w.estimate_calories(rows, rows, {}, 180)
    assert {x["name"] for x in e["by_exercise"]} == {"Assisted Dip", "Push-up", "Dead Hang"} and e["kcal"] > 0


def test_calories_none_for_empty_session():
    assert w.estimate_calories([], [], {}, 180) is None


def test_latest_session_rows_picks_todays_latest_only():
    rows = summary_rows()
    got = w.latest_session_rows(rows, NOW)
    assert {r["session"] for r in got} == {"S-3"} and len(got) == 5
    assert w.latest_session_rows([], NOW) == []
    old = w.parse_rows(sheet([(ts(2), "S-2", "E-2", "Lat Pulldown", "lat pulldowns", 100, 8, "", 3)]))
    assert w.latest_session_rows(old, NOW) == []


def test_format_burn_layout():
    rows = oct12_session()
    text = w.format_burn(w.estimate_calories(rows, rows, {}, 212))
    assert text.startswith("🔥 **Workout burn:** ~") and "active kcal" in text
    assert "By lift:" in text and "Based on your 212 lb weigh-in." in text
    assert text.rstrip().endswith("reps.*") and "_Based" not in text      # the chat renders *italic*, not _italic_
    one = w.parse_rows(sheet([(today_at(17), "S-1", "E-1", "Dead Hang", "dead hang", "", "", 40, 3)]))
    assert "By lift:" not in w.format_burn(w.estimate_calories(one, one, {}, 180))


# ---------------------------------------------------------------------------
# Intent detection
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "lat pulldowns, 100 x 8 x 3",
    "dead hang 40s",
    "face pulls 3 sets of 12",
    "what's my current working weight for lat pulldowns?",
    "what's my PR on squat",
    "did 25 reps",
])
def test_workout_intent_positive(text):
    assert w.looks_like_workout(text)


@pytest.mark.parametrize("text", [
    "chicken breast 6oz",
    "2 slices of toast with butter",
    "protein shake",
    "how am I doing on protein today?",
])
def test_workout_intent_negative(text):
    assert not w.looks_like_workout(text)


def test_workout_intent_cold_start_vocabulary():
    assert w.looks_like_workout("pushups 80")
    assert w.looks_like_workout("dead hang")


def test_workout_intent_via_known_alias():
    assert not w.looks_like_workout("skull crushers")
    assert w.looks_like_workout("skull crushers", {"skull crushers"})


# ---------------------------------------------------------------------------
# Turn classification
# ---------------------------------------------------------------------------

RECENT = NOW - timedelta(minutes=10)


@pytest.mark.parametrize("text,prev_mode,prev_ts,expected", [
    # strong workout signals win regardless of context
    ("lat pulldowns 100x8x3", "", None, True),
    ("did pushups 80 and ate an apple", "", None, True),        # mixed -> case C
    # clear food / done signals beat follow-up context
    ("chicken breast 6oz", "workout", RECENT, False),
    ("time to eat!", "workout", RECENT, False),
    ("breaking my fast now", "workout", RECENT, False),
    ("post-workout shake", "workout", RECENT, False),
    ("done with my workout", "workout", RECENT, False),
    ("workout's over", "workout", RECENT, False),
    ("leaving the gym", "workout", RECENT, False),
    ("how's my protein today?", "workout", RECENT, False),
    # weak gym words with no food signal
    ("heading to the gym", "", None, True),
    # follow-ups depend on the coach's last reply
    ("yes", "workout", RECENT, True),
    ("scratch that", "workout", RECENT, True),
    ("sorry I misread the stack, it was actually one ten not one hundred", "workout", RECENT, True),
    ("yes", "", RECENT, False),
    ("yes", "workout", NOW - timedelta(hours=4), False),
])
def test_is_workout_turn(text, prev_mode, prev_ts, expected):
    assert w.is_workout_turn(text, set(), prev_mode, prev_ts, NOW) is expected


def test_parse_remap_action_without_sets():
    raw = '```json\n{"workout_action": "remap", "entries": [{"exercise": "Cable Pulldown", "raw": "cable pulldown"}]}\n```'
    d = w.parse_workout_directive(raw)
    assert d == {"action": "remap", "entries": [
        {"exercise": "Cable Pulldown", "raw": "cable pulldown", "sets": [], "remap": True}]}


def test_remap_pairs_only_for_flagged_changes():
    entries = [
        {"exercise": "Cable Pulldown", "raw": "cable pulldown", "remap": True},
        {"exercise": "Lat Pulldown", "raw": "lat pulldowns", "remap": True},     # already mapped
        {"exercise": "Squat", "raw": "squats", "remap": False},
    ]
    aliases = {"cable pulldown": "Lat Pulldown", "lat pulldowns": "Lat Pulldown"}
    assert w.remap_pairs(entries, aliases) == {"cable pulldown": "Cable Pulldown"}


# ---------------------------------------------------------------------------
# Zero assistance (assisted machine, no assist) is a real weight
# ---------------------------------------------------------------------------

def _dip_history():
    return w.parse_rows(sheet([
        (ts(5), "S-1", "E-1", "Assisted Dip", "assisted dip", -5, 8, "", 2),
        (ts(1), "S-2", "E-2", "Assisted Dip", "assisted dip", 0, 10, "", 2),
        (ts(1), "S-2", "E-2", "Assisted Dip", "assisted dip", 0, 7, "", 1),
    ]))


def test_zero_assist_reads_as_zero_not_blank():
    rows = _dip_history()
    assert rows[1]["weight"] == 0.0 and rows[1]["weight"] is not None
    st = w.exercise_stats(rows, {}, NOW)["Assisted Dip"]
    assert st["kind"] == "weighted" and st["assisted"] is True
    assert st["pr"] == "0×10"                  # no assistance beats 5 lb assist
    assert st["working"] == pytest.approx(-2.5)
    assert st["last_sets"] == "0×10 ×2, 0×7"
    w.build_snapshot(rows, {}, NOW)


def test_zero_assist_ui_label_and_delta():
    rows = _dip_history()
    assert w._ui_set(rows[1], False)["label"] == "no assist ×10"
    d = w._delta(rows[1], rows[0], "weighted")
    assert d == {"text": "▼ 5 lb assist", "tone": "ok"}


def test_build_rows_writes_zero_only_for_assisted():
    entries = [{"exercise": "Assisted Dip", "raw": "assisted dip", "sets": [(0.0, 10, None)]},
               {"exercise": "Push-up", "raw": "pushups", "sets": [(0.0, 20, None)]}]
    rows, _ = w.build_rows(entries, {}, "2026-12-07 07:39:18", "S-1", "E-1")
    assert rows[0][5] == 0
    assert rows[1][5] == ""


def test_directive_assisted_set_needs_weight():
    ok = w.parse_workout_directive('```json\n{"workout_action": "log", "entries": [{"exercise": "Assisted Dip", '
                                   '"raw": "assisted dip", "sets": [{"weight": 0, "reps": 10, "count": 2}]}]}\n```')
    assert ok["entries"][0]["sets"] == [(0.0, 10, None)] * 2
    # A correction can't ask, so a weightless assisted set is an error there;
    # a "log" is held back by stage_changes() instead (tested below).
    bad = w.parse_workout_directive('```json\n{"workout_action": "replace_last", "entries": [{"exercise": "Assisted Dip", '
                                    '"raw": "assisted dip", "sets": [{"reps": 10, "count": 2}]}]}\n```')
    assert "assistance" in bad["error"]


def test_repeat_guard_treats_zero_and_blank_alike_for_bodyweight():
    saved = w.parse_rows(sheet([(ts(0, hour=17), "S-1", "E-1", "Push-up", "pushups", "", 20, "", 1)]))
    entries = [{"exercise": "Push-up", "raw": "pushups", "sets": [(0.0, 20, None)]}]
    kept, skipped = w.split_repeats(entries, saved, {}, "end workout")
    assert kept == [] and skipped == ["Push-up"]


# ---------------------------------------------------------------------------
# Stage changes: assisted -> bodyweight -> weighted suggests a new exercise
# ---------------------------------------------------------------------------

def _entry(exercise, raw, sets, keep=False):
    return {"exercise": exercise, "raw": raw, "sets": sets, "remap": False, "keep": keep}


def _stage_rows():
    return w.parse_rows(sheet([
        (ts(9), "S-1", "E-1", "Assisted Dip", "assisted dip", -5, 6, "", 1),
        (ts(2), "S-2", "E-2", "Assisted Dip", "assisted dip", 0, 10, "", 2),
        (ts(3), "S-3", "E-3", "Hanging Leg Raise", "hanging leg raise", "", 12, "", 3),
        (ts(3), "S-3", "E-4", "Lat Pulldown", "lat pulldown", 100, 8, "", 3),
    ]))


def test_stage_names():
    assert w.base_name("Assisted Dip") == "Dip"
    assert w.stage_name("Assisted Pull-up", "bodyweight") == "Pull-up"
    assert w.stage_name("Assisted Dip", "weighted") == "Weighted Dip"
    assert w.stage_name("Hanging Leg Raise", "weighted") == "Weighted Hanging Leg Raise"


def test_assisted_reps_only_is_held_and_suggests_bodyweight():
    al = {"assisted dip": "Assisted Dip"}
    kept, held = w.stage_changes([_entry("Assisted Dip", "assisted dip", [(None, 10, None)] * 2)],
                                 _stage_rows(), al)
    assert kept == []
    h = held[0]
    assert (h["exercise"], h["from"], h["to"], h["suggest"]) == ("Assisted Dip", "assisted", "bodyweight", "Dip")
    assert h["last"].startswith("no assist × 10")
    note = w.stage_notice(held)
    assert "**Dip**" in note and "0 if none" in note


def test_assisted_zero_or_negative_is_saved():
    al = {"assisted dip": "Assisted Dip"}
    for wt in (0.0, -10.0):
        kept, held = w.stage_changes([_entry("Assisted Dip", "assisted dip", [(wt, 8, None)])], _stage_rows(), al)
        assert held == [] and len(kept) == 1


def test_assisted_positive_weight_suggests_weighted():
    al = {"assisted dip": "Assisted Dip"}
    _, held = w.stage_changes([_entry("Assisted Dip", "assisted dip", [(10.0, 8, None)])], _stage_rows(), al)
    assert held[0]["to"] == "weighted" and held[0]["suggest"] == "Weighted Dip"
    assert "say **keep**" in w.stage_notice(held)


def test_bodyweight_with_added_weight_suggests_weighted():
    _, held = w.stage_changes([_entry("Hanging Leg Raise", "hanging leg raise", [(5.0, 10, None)])],
                              _stage_rows(), {})
    assert held[0]["from"] == "bodyweight" and held[0]["suggest"] == "Weighted Hanging Leg Raise"


def test_no_stage_change_for_normal_or_new_or_kept():
    rows, al = _stage_rows(), {"assisted dip": "Assisted Dip"}
    entries = [
        _entry("Lat Pulldown", "lat pulldown", [(110.0, 8, None)]),             # weighted stays weighted
        _entry("Lat Pulldown", "lat pulldown", [(None, 8, None)]),              # going down never asks
        _entry("Face Pull", "face pull", [(40.0, 12, None)]),                   # new exercise
        _entry("Hanging Leg Raise", "hanging leg raise", [(None, 15, None)]),   # bodyweight stays
        _entry("Assisted Dip", "assisted dip", [(None, 10, None)], keep=True),  # user said keep
    ]
    kept, held = w.stage_changes(entries, rows, al)
    assert held == [] and len(kept) == 5


def test_kept_weightless_assisted_set_is_written_as_zero():
    rows, _ = w.build_rows([_entry("Assisted Dip", "assisted dip", [(None, 10, None)], keep=True)],
                           {}, "2026-12-07 07:39:18", "S-1", "E-1")
    assert rows[0][5] == 0


def test_graduated_exercise_logs_under_new_name():
    # After "new exercise": raw "dips" isn't an Assisted Dip alias, so it lands on Dip
    al = {"assisted dip": "Assisted Dip"}
    kept, held = w.stage_changes([_entry("Dip", "dips", [(None, 10, None)])], _stage_rows(), al)
    assert held == [] and w.resolve_canonical("dips", "Dip", al) == "Dip"


def test_directive_carries_keep_flag():
    d = w.parse_workout_directive('```json\n{"workout_action": "log", "entries": [{"exercise": "Assisted Dip", '
                                  '"raw": "assisted dip", "keep_exercise": true, "sets": [{"reps": 10}]}]}\n```')
    assert d["entries"][0]["keep"] is True


@pytest.mark.parametrize("query,name", [
    (q, n) for q in ("press", "bench", "chest")
    for n in ("Supine Press", "Smith Machine Bench Press", "Bench Press")])
def test_search_text_covers_chest_presses(query, name):
    assert query in w.search_text(name, []).split()


def test_search_text_groups():
    words = lambda name, *aliases: w.search_text(name, list(aliases)).split()
    assert "chest" not in words("Leg Press") and "chest" not in words("Overhead Shoulder Press")
    assert "chest" not in words("Rear Delt Fly")
    assert "bicep" in words("Hammer Curl") and "bicep" not in words("Leg Curl")
    assert "rdls" in words("Romanian Deadlift", "rdls")
