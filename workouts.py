"""RatioTen – workout tracking logic.

Pure functions only (no sheet I/O) so everything here is unit-testable.
server.py owns reading/writing the Workout_Logs and Exercise_Aliases tabs and
calls into this module for normalisation, set collapsing, session assignment,
stats and prompt building.

Exercise identity is resolved at READ time: each row's Raw Input is reduced to
an alias key and looked up in the Exercise_Aliases tab, so re-pointing an alias
in the sheet regroups history retroactively.  The stored Exercise column is the
fallback when a row's alias key isn't in the table.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from typing import Optional

from constants import LIVE_SESSION_MINUTES, SESSION_GAP_HOURS, WORKING_WEIGHT_SESSIONS

TS_FMT = "%Y-%m-%d %H:%M:%S"

# ---------------------------------------------------------------------------
# Alias normalisation
# ---------------------------------------------------------------------------

# A number plus any unit glued to it: "100", "40s", "2.5kg", "90 sec", "8x3"
_NUM_UNIT_RE = re.compile(
    r"\d+(?:\.\d+)?\s*(?:lbs?|kgs?|secs?|seconds?|mins?|minutes?|reps?|sets?|s|m)?\b",
    re.IGNORECASE,
)
# Filler words left behind once the numbers are gone
_FILLER_WORDS = {"x", "of", "for", "at", "reps", "rep", "sets", "set", "lb", "lbs",
                 "kg", "s", "sec", "secs", "seconds", "min", "mins", "minutes",
                 "each", "and", "with", "did", "just"}


def alias_key(raw: str) -> str:
    """Reduce a raw exercise phrase to a lookup key.

    "Lat pulldowns, 100 x 8 x 3" -> "lat pulldowns"
    "floor pushups 20x4"         -> "floor pushups"
    "dead hang 40s, 35s"         -> "dead hang"
    """
    text = str(raw or "").lower().replace("×", " x ")
    text = re.sub(r"(\d)\s*x\s*(?=\d)", r"\1 x ", text)   # "100x8x3" -> "100 x 8 x 3"
    text = _NUM_UNIT_RE.sub(" ", text)
    text = re.sub(r"[^a-z\s-]", " ", text)
    words = [w.strip("-") for w in text.split()]
    words = [w for w in words if w and w not in _FILLER_WORDS]
    return " ".join(words)


# ---------------------------------------------------------------------------
# Set handling
# ---------------------------------------------------------------------------

def _num(val) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if f > 0 else None


def _int(val) -> Optional[int]:
    f = _num(val)
    return int(round(f)) if f is not None else None


def _weight(val) -> Optional[float]:
    """Weight in lb.  NEGATIVE = machine assistance (assisted dip 50 → -50), so
    "bigger is better" holds for every stat: -45 beats -50.  Blank → None.

    An explicit 0 stays 0.0: on an assisted machine it means "no assistance",
    a real value.  0.0 is falsy, so bodyweight code paths treat it like None;
    code that must tell the two apart checks `is not None`."""
    if val is None or (isinstance(val, str) and val.strip() == ""):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def is_assisted_name(name: str) -> bool:
    """Assisted machines are their own exercises, always named "Assisted …"."""
    return str(name or "").strip().lower().startswith("assisted")


def _assisted(rows: list[dict]) -> bool:
    """Every recorded weight is assistance (negative) or none (0)."""
    ws = [r["weight"] for r in rows if r["weight"] is not None]
    return bool(ws) and all(w <= 0 for w in ws)


class IncompleteSetError(ValueError):
    """A set had a weight but neither reps nor a duration."""


def expand_sets(sets: list) -> list[tuple]:
    """Directive set dicts -> one (weight, reps, duration) tuple per performed set.

    Each dict may carry weight / reps / duration_sec and an optional count.
    Reps and duration are mutually exclusive; if both arrive, reps win.
    A set with neither reps nor duration raises IncompleteSetError — the coach
    is told to ask for reps instead, so this only fires on model error and
    must never be silently dropped.
    """
    out = []
    for s in sets or []:
        if not isinstance(s, dict):
            continue
        weight = _weight(s.get("weight"))
        reps = _int(s.get("reps"))
        duration = None if reps else _int(s.get("duration_sec"))
        if not reps and not duration:
            raise IncompleteSetError("set without reps or duration")
        count = _int(s.get("count")) or 1
        out.extend([(weight, reps, duration)] * count)
    return out


def collapse_sets(expanded: list[tuple]) -> list[tuple]:
    """Hybrid row grain: consecutive identical sets collapse into one row.

    [(100,8,None)]*3                -> [(100,8,None,3)]
    [(100,8,None),(110,6,None)]     -> [(100,8,None,1),(110,6,None,1)]
    """
    rows: list[list] = []
    for s in expanded:
        if rows and tuple(rows[-1][:3]) == s:
            rows[-1][3] += 1
        else:
            rows.append([*s, 1])
    return [tuple(r) for r in rows]


# ---------------------------------------------------------------------------
# Sessions & IDs
# ---------------------------------------------------------------------------

def assign_session(last_ts: Optional[datetime], last_session: str, now: datetime,
                   gap_hours: float = SESSION_GAP_HOURS) -> str:
    """Reuse the previous session if the last set was within the gap, else start one."""
    if last_ts is not None and last_session and (now - last_ts) <= timedelta(hours=gap_hours):
        return last_session
    return now.strftime("S-%Y%m%d-%H%M")


def new_entry_id(now: datetime) -> str:
    return now.strftime("E-%Y%m%d-%H%M%S")


# ---------------------------------------------------------------------------
# Workout start times (Workout_Starts tab)
# ---------------------------------------------------------------------------
# A set's timestamp is when it was LOGGED, so it can't say when the workout
# began.  The Workout_Starts tab is an append-only record of start times; the
# newest record that fits a session wins, so a correction is just another row.

_NOT_A_START_RE = re.compile(r"\?|\bstart\s*(?:time|timestamp)\b", re.I)
_START_ANNOUNCE_RE = re.compile(
    r"^\s*workout\b"
    r"|\b(?:start(?:ing)?|beginning)\b.*\b(?:workout|walk|run|jog|bike|cardio|lifting|session|warm[\s-]?up)\b"
    r"|\b(?:at\s+the\s+gym|gym\s+time)\b", re.I)
_STARTING_RE = re.compile(r"\b(?:starting|start|started|beginning|about\s+to|heading\s+out)\b", re.I)
_COMPLETED_RE = re.compile(r"\b(?:complete|completed|finished|finish|done|did)\b", re.I)


def announces_start(text: str) -> bool:
    """The message says a workout is beginning ("Workout leg day", "starting my walk")."""
    t = str(text or "")
    return bool(_START_ANNOUNCE_RE.search(t)) and not _NOT_A_START_RE.search(t) \
        and not workout_over_signal(t)


def says_starting(text: str) -> bool:
    """"starting 20 min walk" (still to be done) as opposed to "completed 20 min walk"."""
    t = str(text or "")
    return bool(_STARTING_RE.search(t)) and not _COMPLETED_RE.search(t) and not _NOT_A_START_RE.search(t)


def parse_starts(values: list[list]) -> list[dict]:
    """Workout_Starts get_all_values() -> [{start, open_entry}] in sheet order."""
    out = []
    for r in values[1:]:
        r = list(r) + [""] * (4 - len(r))
        try:
            start = datetime.strptime(str(r[0]).strip(), TS_FMT)
        except ValueError:
            continue
        out.append({"start": start, "source": str(r[1]).strip(), "open_entry": str(r[3]).strip()})
    return out


def open_entry_id(records: list[dict]) -> str:
    """Entry logged as "starting" and not yet reported finished, or ""."""
    for rec in reversed(records):
        if rec["source"] == "finished":
            return ""
        if rec["open_entry"]:
            return rec["open_entry"]
    return ""


def session_starts(rows: list[dict], records: list[dict],
                   gap_hours: float = SESSION_GAP_HOURS) -> dict[str, datetime]:
    """{session id: recorded start} for every session that has one."""
    by: dict[str, list[datetime]] = {}
    for r in rows:
        by.setdefault(_sid(r), []).append(r["ts"])
    out, prev_end = {}, None
    for sid, stamps in sorted(by.items(), key=lambda kv: min(kv[1])):
        first, last = min(stamps), max(stamps)
        for rec in records:
            s = rec["start"]
            if first - timedelta(hours=gap_hours) <= s <= last and (prev_end is None or s > prev_end):
                out[sid] = s
        prev_end = last
    return out


def pending_start(rows: list[dict], records: list[dict], now: datetime,
                  max_age: timedelta = timedelta(hours=SESSION_GAP_HOURS)) -> Optional[datetime]:
    """A recorded start that no logged set belongs to yet."""
    last = max((r["ts"] for r in rows), default=None)
    found = None
    for rec in records:
        s = rec["start"]
        if now - max_age <= s <= now and (last is None or s > last):
            found = s
    return found


def fmt_clock(ts: datetime) -> str:
    return ts.strftime("%I:%M %p").lstrip("0")


def resolve_start_time(time_text: str, minutes_ago, now: datetime) -> Optional[datetime]:
    """A "set_start" directive -> today's datetime, or None if unusable or in the future."""
    mins = _num(minutes_ago)
    if mins is not None:
        return (now - timedelta(minutes=mins)).replace(microsecond=0)
    try:
        t = datetime.strptime(str(time_text or "").strip(), "%H:%M").time()
    except ValueError:
        return None
    start = datetime.combine(now.date(), t)
    return start if start <= now else None


# ---------------------------------------------------------------------------
# Model-written calorie blocks
# ---------------------------------------------------------------------------
# Only the app calculates calories burned.  The coach has copied the app's block
# out of chat history with invented numbers, so these lines are removed from
# anything the model writes.

_BURN_HEAD_RE = re.compile(r"^\W*workout\s+burn\b[^0-9\n]{0,12}\d", re.I)
_BURN_TAIL_RE = re.compile(r"^\W*(?:by\s+lift\s*:|based\s+on\s+(?:your|an\s+assumed)\s+[\d.]+\s*lb)", re.I)


def is_burn_line(line: str) -> bool:
    return bool(_BURN_HEAD_RE.match(line) or _BURN_TAIL_RE.match(line))


def split_burn(text: str) -> tuple[str, str]:
    """(text without any calorie block, the headline of the last block or "")."""
    kept, head = [], ""
    for line in str(text or "").split("\n"):
        if _BURN_HEAD_RE.match(line):
            head = line.replace("*", "").replace("🔥", "").strip()
        if not is_burn_line(line):
            kept.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip(), head


# ---------------------------------------------------------------------------
# Row parsing
# ---------------------------------------------------------------------------

def parse_rows(values: list[list]) -> list[dict]:
    """Workout_Logs get_all_values() output -> list of row dicts (header skipped).

    Each dict also carries `row` (1-based sheet row number) for delete/replace.
    """
    rows = []
    for i, r in enumerate(values[1:], start=2):
        r = list(r) + [""] * (9 - len(r))
        try:
            ts = datetime.strptime(str(r[0]).strip(), TS_FMT)
        except ValueError:
            continue
        rows.append({
            "row": i,
            "ts": ts,
            "session": str(r[1]).strip(),
            "entry": str(r[2]).strip(),
            "exercise": str(r[3]).strip(),
            "raw": str(r[4]).strip(),
            "weight": _weight(r[5]),
            "reps": _int(r[6]),
            "duration": _int(r[7]),
            "sets": _int(r[8]) or 1,
        })
    return rows


def parse_aliases(values: list[list]) -> dict[str, str]:
    """Exercise_Aliases get_all_values() -> {alias_key: canonical}.  Later rows win."""
    out = {}
    for r in values[1:]:
        if len(r) < 2:
            continue
        key = alias_key(r[0])
        canon = str(r[1]).strip()
        if key and canon:
            out[key] = canon
    return out


def resolve_exercise(row: dict, aliases: dict[str, str]) -> str:
    return aliases.get(alias_key(row.get("raw", "")), "") or row.get("exercise", "")


def resolve_canonical(raw: str, model_exercise: str, aliases: dict[str, str]) -> str:
    """At write time the alias table wins over the model's suggestion.

    A deliberate remap updates `aliases` BEFORE this runs (see remap_pairs), so
    the user's chat correction flows through the same path.
    """
    key = alias_key(raw)
    if key and key in aliases:
        return aliases[key]
    return str(model_exercise or "").strip() or key.title()


def canonical_names(rows: list[dict], aliases: dict[str, str]) -> set[str]:
    names = set(aliases.values())
    names.update(resolve_exercise(r, aliases) for r in rows)
    names.discard("")
    return names


# ---------------------------------------------------------------------------
# Stats
# ---------------------------------------------------------------------------

def _fmt_num(x: float) -> str:
    return f"{x:.1f}".rstrip("0").rstrip(".")


def _fmt_dur(sec: int) -> str:
    if sec < 60:
        return f"{sec}s"
    m, s = divmod(sec, 60)
    return f"{m}m{s:02d}s" if s else f"{m}m"


def fmt_set(row: dict) -> str:
    """Compact set notation: 100×8 ×3 | 20 reps ×4 | 40s | 25 lb × 30s."""
    parts = []
    has_w = row.get("weight") is not None
    if has_w and row.get("reps"):
        body = f"{_fmt_num(row['weight'])}×{row['reps']}"
    elif row.get("reps"):
        body = f"{row['reps']} reps"
    elif has_w and row.get("duration"):
        body = f"{_fmt_num(row['weight'])} lb × {_fmt_dur(row['duration'])}"
    else:
        body = _fmt_dur(row.get("duration") or 0)
    parts.append(body)
    if row.get("sets", 1) > 1:
        parts.append(f"×{row['sets']}")
    return " ".join(parts)


def exercise_kind(rows: list[dict]) -> str:
    if any(r["weight"] is not None for r in rows):
        return "weighted"
    if any(r["duration"] for r in rows):
        return "timed"
    return "bodyweight"


def _top_key(kind: str):
    if kind == "weighted":
        return lambda r: (r["weight"] or 0, r["reps"] or 0, r["duration"] or 0)
    if kind == "timed":
        return lambda r: (r["duration"] or 0,)
    return lambda r: (r["reps"] or 0,)


def _fmt_top(row: dict, kind: str) -> str:
    # A "weighted" exercise can still have a set logged with no weight at all.
    if kind == "weighted" and row["weight"] is not None:
        if row["reps"]:
            return f"{_fmt_num(row['weight'])}×{row['reps']}"
        return f"{_fmt_num(row['weight'])} lb × {_fmt_dur(row['duration'] or 0)}"
    if kind == "timed":
        return _fmt_dur(row["duration"] or 0)
    return f"{row['reps']} reps"


def _group_sessions(rows: list[dict]) -> list[tuple[str, list[dict]]]:
    """Rows for one exercise -> [(session_id, rows)] oldest first."""
    order: list[str] = []
    by: dict[str, list[dict]] = {}
    for r in sorted(rows, key=lambda r: r["ts"]):
        sid = r["session"] or r["ts"].strftime("S-%Y%m%d")
        if sid not in by:
            by[sid] = []
            order.append(sid)
        by[sid].append(r)
    return [(sid, by[sid]) for sid in order]


def current_session_id(rows: list[dict], now: datetime,
                       gap_hours: float = SESSION_GAP_HOURS) -> Optional[str]:
    """Session that a set logged right now would join, if any."""
    if not rows:
        return None
    last = max(rows, key=lambda r: r["ts"])
    if (now - last["ts"]) <= timedelta(hours=gap_hours):
        return last["session"]
    return None


def exercise_stats(rows: list[dict], aliases: dict[str, str], now: datetime,
                   n_sessions: int = WORKING_WEIGHT_SESSIONS) -> dict[str, dict]:
    """Per-exercise stats keyed by canonical name.

    working  — avg top-set weight over the last n completed-or-current sessions
               (weighted exercises only; None for bodyweight/timed)
    pr       — best top set ever, with its date
    last     — most recent session BEFORE the current one (for "vs last time")
    today    — sets in the current session, if any
    """
    current = current_session_id(rows, now)
    grouped: dict[str, list[dict]] = {}
    for r in rows:
        grouped.setdefault(resolve_exercise(r, aliases), []).append(r)
    grouped.pop("", None)

    stats = {}
    for name, ex_rows in grouped.items():
        kind = exercise_kind(ex_rows)
        key = _top_key(kind)
        sessions = _group_sessions(ex_rows)
        tops = [(sid, max(srows, key=key), srows) for sid, srows in sessions]

        working = None
        if kind == "weighted":
            weights = [t["weight"] for _, t, _ in tops if t["weight"] is not None][-n_sessions:]
            if weights:
                working = sum(weights) / len(weights)

        pr_sid, pr_row, _ = max(tops, key=lambda t: key(t[1]))
        prior = [t for t in tops if t[0] != current]
        last = prior[-1] if prior else None
        today = next((srows for sid, _, srows in tops if sid == current), [])

        stats[name] = {
            "kind": kind,
            "assisted": kind == "weighted" and _assisted(ex_rows),
            "working": working,
            "pr": _fmt_top(pr_row, kind),
            "pr_date": pr_row["ts"].strftime("%Y-%m-%d"),
            "last_date": last[2][0]["ts"].strftime("%Y-%m-%d") if last else None,
            "last_sets": ", ".join(fmt_set(r) for r in last[2]) if last else None,
            "last_top": _fmt_top(last[1], kind) if last else None,
            "today_sets": ", ".join(fmt_set(r) for r in today) if today else None,
            "sessions": len(sessions),
            "last_ts": max(r["ts"] for r in ex_rows),
        }
    return stats


# ---------------------------------------------------------------------------
# Session summary (Log-screen session card + timeline markers)
# ---------------------------------------------------------------------------

def _sid(row: dict) -> str:
    return row["session"] or row["ts"].strftime("S-%Y%m%d")


def _ui_set(row: dict, is_pr: bool) -> dict:
    """One set chip.  `count` renders as a small ×N badge on the chip."""
    w, reps, dur = row["weight"], row["reps"], row["duration"]
    if w is not None and w <= 0:
        label = ("no assist" if w == 0 else f"{_fmt_num(abs(w))} assist") + (f" ×{reps}" if reps else f" · {_fmt_dur(dur or 0)}")
    elif w and reps:
        label = f"{_fmt_num(w)}×{reps}"
    elif w:
        label = f"{_fmt_num(w)} lb · {_fmt_dur(dur or 0)}"
    elif reps:
        label = f"{reps} reps"
    else:
        label = _fmt_dur(dur or 0)
    return {"label": label, "count": row["sets"], "pr": is_pr}


def _signed(n: float, unit: str) -> str:
    return f"{_fmt_num(abs(n))}{unit}"


def _delta(top: dict, last: Optional[dict], kind: str) -> dict:
    """Change of this session's top set vs the previous session's top set.

    tone: ok (improved) | flat (same) | down (lower) | new (no history).
    For assisted lifts (negative weight) LESS assistance is the improvement.
    """
    if last is None:
        return {"text": "New", "tone": "new"}
    if kind == "weighted":
        dw = (top["weight"] or 0) - (last["weight"] or 0)
        if dw:
            assisted = _assisted([top, last])
            # Assistance shrinking (dw > 0) reads as "▼ N lb assist" but is an improvement.
            arrow = ("▼" if dw > 0 else "▲") if assisted else ("▲" if dw > 0 else "▼")
            return {"text": f"{arrow} {_signed(dw, ' lb assist' if assisted else ' lb')}",
                    "tone": "ok" if dw > 0 else "down"}
        dr = (top["reps"] or 0) - (last["reps"] or 0)
        if dr:
            return {"text": ("▲ " if dr > 0 else "▼ ") + _signed(dr, " reps"),
                    "tone": "ok" if dr > 0 else "down"}
    elif kind == "timed":
        ds = (top["duration"] or 0) - (last["duration"] or 0)
        if ds:
            return {"text": ("▲ " if ds > 0 else "▼ ") + _signed(ds, "s"),
                    "tone": "ok" if ds > 0 else "down"}
    else:
        dr = (top["reps"] or 0) - (last["reps"] or 0)
        if dr:
            return {"text": ("▲ " if dr > 0 else "▼ ") + _signed(dr, " reps"),
                    "tone": "ok" if dr > 0 else "down"}
    return {"text": "= last", "tone": "flat"}


def session_summary(rows: list[dict], aliases: dict[str, str], now: datetime,
                    live_minutes: int = LIVE_SESSION_MINUTES,
                    starts: Optional[dict] = None) -> Optional[dict]:
    """The latest session whose last set is today, shaped for the Log screen.

    Returns None when nothing was logged today.  `live` is true while the last
    set is newer than `live_minutes`; afterwards the UI collapses the card.
    """
    todays = [r for r in rows if r["ts"].date() == now.date()]
    if not todays:
        return None
    last_row = max(todays, key=lambda r: (r["ts"], r["row"]))
    sid = _sid(last_row)
    sess = sorted((r for r in rows if _sid(r) == sid), key=lambda r: (r["ts"], r["row"]))

    by_ex: dict[str, list[dict]] = {}
    for r in rows:
        by_ex.setdefault(resolve_exercise(r, aliases), []).append(r)

    exercises, order = [], []
    for r in sess:
        name = resolve_exercise(r, aliases)
        if name and name not in order:
            order.append(name)
    for name in order:
        cur = [r for r in sess if resolve_exercise(r, aliases) == name]
        kind = exercise_kind(by_ex[name])
        key = _top_key(kind)
        top = max(cur, key=key)
        priors = [max(srows, key=key) for s2, srows in _group_sessions(by_ex[name]) if s2 != sid
                  and max(r["ts"] for r in srows) < min(r["ts"] for r in cur)]
        is_pr = bool(priors) and key(top) > max(key(t) for t in priors)
        exercises.append({
            "name": name,
            "kind": kind,
            "assisted": kind == "weighted" and _assisted(by_ex[name]),
            "pr": is_pr,
            "delta": _delta(top, priors[-1] if priors else None, kind),
            "sets": [_ui_set(r, is_pr and r is top) for r in cur],
            "n_sets": sum(r["sets"] for r in cur),
        })

    start, end = (starts or {}).get(sid) or sess[0]["ts"], max(r["ts"] for r in sess)
    live = (now - end) <= timedelta(minutes=live_minutes)
    elapsed = (now if live else end) - start
    return {
        "session": sid,
        "live": live,
        "started": start.strftime("%H:%M"),
        "last_set": end.strftime("%H:%M"),
        "elapsed_min": max(0, int(elapsed.total_seconds() // 60)),
        "n_exercises": len(exercises),
        "n_sets": sum(e["n_sets"] for e in exercises),
        "exercises": exercises,
    }


def session_markers(rows: list[dict], aliases: dict[str, str], now: datetime,
                    starts: Optional[dict] = None) -> list[dict]:
    """One timeline marker per session that has a set today: {start, title}."""
    todays = {_sid(r) for r in rows if r["ts"].date() == now.date()}
    out = []
    for sid in sorted(todays):
        sess = sorted((r for r in rows if _sid(r) == sid), key=lambda r: r["ts"])
        names = []
        for r in sess:
            n = resolve_exercise(r, aliases)
            if n and n not in names:
                names.append(n)
        out.append({"ts": (starts or {}).get(sid) or sess[0]["ts"], "title": "Training: " + ", ".join(names)})
    return sorted(out, key=lambda m: m["ts"])


# ---------------------------------------------------------------------------
# Train tab: weekly summary, exercise list, exercise detail
# ---------------------------------------------------------------------------

SPARK_SESSIONS = 8      # points in a list-card sparkline
DETAIL_SESSIONS = 30    # points in the detail chart
HISTORY_SESSIONS = 8    # sessions listed under the chart


def _metric(row: dict, kind: str) -> float:
    """The number a session's top set is plotted by (up is always better)."""
    if kind == "weighted":
        return row["weight"] or 0
    if kind == "timed":
        return row["duration"] or 0
    return row["reps"] or 0


def _top_label(row: dict) -> str:
    return _ui_set(row, False)["label"]


def _big_number(kind: str, assisted: bool, working: Optional[float], best_row: dict) -> dict:
    """Headline figure for an exercise card / sheet."""
    if kind == "weighted" and working is not None:
        return {"value": _fmt_num(round(abs(working), 1)),
                "unit": "lb assist" if assisted else "lb working"}
    if kind == "timed":
        return {"value": _fmt_dur(best_row["duration"] or 0), "unit": "best"}
    if kind == "bodyweight":
        return {"value": str(best_row["reps"] or 0), "unit": "reps best"}
    return {"value": "—", "unit": ""}


def _exercise_sessions(ex_rows: list[dict], kind: str) -> list[dict]:
    """One dict per session, oldest first: top set, plotted value, PR flag."""
    key = _top_key(kind)
    out, best = [], None
    for sid, srows in _group_sessions(ex_rows):
        top = max(srows, key=key)
        is_pr = best is not None and key(top) > best
        best = key(top) if best is None else max(best, key(top))
        out.append({"sid": sid, "rows": srows, "top": top, "value": _metric(top, kind),
                    "date": srows[0]["ts"].strftime("%Y-%m-%d"), "pr": is_pr})
    return out


def _ex_common(name: str, ex_rows: list[dict], n_sessions: int = WORKING_WEIGHT_SESSIONS) -> dict:
    kind = exercise_kind(ex_rows)
    assisted = kind == "weighted" and _assisted(ex_rows)
    sessions = _exercise_sessions(ex_rows, kind)
    working = None
    if kind == "weighted":
        ws = [s["top"]["weight"] for s in sessions if s["top"]["weight"] is not None][-n_sessions:]
        working = sum(ws) / len(ws) if ws else None
    key = _top_key(kind)
    best = max(sessions, key=lambda s: key(s["top"]))
    return {"kind": kind, "assisted": assisted, "sessions": sessions, "working": working, "best": best,
            "big": _big_number(kind, assisted, working, best["top"])}


# Muscle group / movement words for the Train tab search, matched against the
# exercise name so a newly logged exercise is covered without any setup.
_SEARCH_TAGS = [(re.compile(pattern), tags) for pattern, tags in (
    (r"^(?!.*\b(?:leg|overhead|shoulder|military|arnold|pallof)\b).*\bpress\b", "chest bench push"),
    (r"^(?!.*\brear\b).*\b(?:fly|flye|flys|pec)\b", "chest"),
    (r"\bpush[\s-]?ups?\b|\bdips?\b", "chest push tricep arms pushup"),
    (r"\b(?:overhead|shoulder|military|arnold)\b", "shoulder delts push"),
    (r"\b(?:lat|lateral|front)\s+raise|y[\s-]raise|\bdelts?\b", "shoulder delts"),
    (r"\b(?:pulldown|pull[\s-]?up|chin[\s-]?up|row|rear delt)|\bback extension|\bdeadlift", "back pull"),
    (r"^(?!.*\bleg\b).*\bcurls?\b", "bicep arms pull"),
    (r"\btricep|\bskull|\bpush\s?down", "tricep arms push"),
    (r"\bleg (?:press|curl|extension)|\bsquat|\blunge|\bdeadlift|\bhip thrust|\bcalf", "legs"),
    (r"\bleg curl|\bromanian|\brdl", "hamstring"),
    (r"\bleg extension|\bleg press|\bsquat", "quads"),
    (r"\bhip thrust|\bromanian|\bglute", "glutes"),
    (r"\bab\b|\bcrunch|\bplank|(?:leg|knee) raise|\bpallof|\bwoodchop|\btorso|\bdead bug|\boblique|\bsit[\s-]?up|\bmed ball",
     "core abs"),
    (r"\bwalk|\btreadmill|\brun\b|\bbike|\belliptical|\bstair", "cardio"),
)]


def search_text(name: str, alias_keys: list[str]) -> str:
    """The words a Train tab search can match: name, aliases, muscle groups."""
    low = name.lower()
    words = " ".join([low, *alias_keys, *(tags for rx, tags in _SEARCH_TAGS if rx.search(low))])
    return " ".join(dict.fromkeys(re.findall(r"[a-z0-9]+", words)))


def _week_start(now: datetime) -> datetime:
    return (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)


def train_summary(rows: list[dict], aliases: dict[str, str], now: datetime) -> dict:
    """Everything the Train tab list needs in one payload."""
    monday = _week_start(now)
    starts = {}
    for r in rows:
        sid = _sid(r)
        starts[sid] = min(starts.get(sid, r["ts"]), r["ts"])
    this_week = [t for t in starts.values() if monday <= t < monday + timedelta(days=7)]
    last_week = [t for t in starts.values() if monday - timedelta(days=7) <= t < monday]
    days = [any(t.date() == (monday + timedelta(days=i)).date() for t in this_week) for i in range(7)]

    grouped: dict[str, list[dict]] = {}
    for r in rows:
        grouped.setdefault(resolve_exercise(r, aliases), []).append(r)
    grouped.pop("", None)

    exercises = []
    for name, ex_rows in grouped.items():
        c = _ex_common(name, ex_rows)
        sessions, latest = c["sessions"], c["sessions"][-1]
        exercises.append({
            "name": name, "kind": c["kind"], "assisted": c["assisted"], "big": c["big"],
            "search": search_text(name, sorted(k for k, v in aliases.items() if v == name)),
            "spark": [s["value"] for s in sessions][-SPARK_SESSIONS:],
            "pr": _top_label(c["best"]["top"]), "pr_date": c["best"]["date"],
            "last": _top_label(latest["top"]), "last_date": latest["date"],
            "n_sessions": len(sessions),
            "last_ts": max(r["ts"] for r in ex_rows),
        })
    exercises.sort(key=lambda e: e["last_ts"], reverse=True)
    for e in exercises:
        e["last_ts"] = e["last_ts"].strftime(TS_FMT)
    return {
        "today": now.strftime("%Y-%m-%d"),
        "week": {"sessions": len(this_week), "last_week": len(last_week), "days": days,
                 "today_idx": now.weekday()},
        "exercises": exercises,
    }


def exercise_detail(rows: list[dict], aliases: dict[str, str], name: str, now: datetime) -> Optional[dict]:
    """Detail-sheet payload for one canonical exercise, or None if unknown."""
    ex_rows = [r for r in rows if resolve_exercise(r, aliases) == name]
    names = sorted(canonical_names(rows, aliases))
    if not ex_rows and name not in names:
        return None
    alias_keys = sorted(k for k, v in aliases.items() if v == name)
    base = {"name": name, "today": now.strftime("%Y-%m-%d"), "aliases": alias_keys, "exercises": names}
    if not ex_rows:
        return {**base, "kind": "bodyweight", "assisted": False, "big": {"value": "—", "unit": ""},
                "pr": None, "pr_date": None, "last_sets": [], "last_date": None, "n_sessions": 0,
                "series": [], "working": None, "history": [], "first_date": None}

    c = _ex_common(name, ex_rows)
    sessions = c["sessions"]
    latest = sessions[-1]
    history = []
    for s in reversed(sessions[-HISTORY_SESSIONS:]):
        top_row = s["top"]
        history.append({"date": s["date"], "pr": s["pr"],
                        "sets": [_ui_set(r, s["pr"] and r is top_row) for r in s["rows"]]})
    return {
        **base,
        "kind": c["kind"], "assisted": c["assisted"], "big": c["big"],
        "working": c["working"],
        "pr": _top_label(c["best"]["top"]), "pr_date": c["best"]["date"],
        "last_date": latest["date"], "n_sessions": len(sessions),
        "first_date": sessions[0]["date"],
        "series": [{"date": s["date"], "value": s["value"], "label": _top_label(s["top"]), "pr": s["pr"]}
                   for s in sessions[-DETAIL_SESSIONS:]],
        "history": history,
    }


def rename_keys(rows: list[dict], aliases: dict[str, str], old: str, new: str) -> dict[str, str]:
    """Alias keys to re-point when an exercise is renamed (or merged into another).

    Covers every alias that maps to `old`, every raw phrase of rows that resolve
    to `old` (so rows whose alias line was deleted still follow), and the new
    name's own key so typing it directly resolves.
    """
    keys = {k for k, v in aliases.items() if v == old}
    keys |= {alias_key(r["raw"]) for r in rows if resolve_exercise(r, aliases) == old}
    keys.add(alias_key(old))
    keys.add(alias_key(new))
    return {k: new for k in keys if k}


# ---------------------------------------------------------------------------
# Calories burned (end-of-workout estimate)
# ---------------------------------------------------------------------------
# MET method (Compendium of Physical Activities).  Resistance-training METs
# already include normal rest between sets.  We report ACTIVE kcal,
# (MET - 1) x kg x hours, so the figure doesn't double-count the resting burn
# that's already in a daily baseline.  This is an estimate, not a measurement.

MET_HEAVY = 6.0        # lifting at >= ~80% of the lifter's own estimated 1RM
MET_MODERATE = 5.0     # 60-80% of est. 1RM
MET_LIGHT = 3.5        # < 60% of est. 1RM
MET_BODYWEIGHT = 5.0   # push-ups, pull-ups, dips, ...
MET_ASSISTED = 5.0     # assisted dips / pull-ups
MET_TIMED = 3.5        # isometric holds (dead hang, plank)
MET_IDLE = 2.0         # setup, machine changes, extra rest between exercises
SEC_PER_REP = 3        # tempo: how long one rep takes
DEFAULT_BODYWEIGHT_LB = 175
LB_PER_KG = 2.20462
BURN_MARKER = "Workout burn"     # also how the server spots an already-reported session
BURN_RANGE = 0.20                # shown range: +/- 20%


def latest_session_rows(rows: list[dict], now: datetime) -> list[dict]:
    """Rows of the latest session whose last set is today (same pick as session_summary)."""
    todays = [r for r in rows if r["ts"].date() == now.date()]
    if not todays:
        return []
    sid = _sid(max(todays, key=lambda r: (r["ts"], r["row"])))
    return sorted((r for r in rows if _sid(r) == sid), key=lambda r: (r["ts"], r["row"]))


def _round5(x: float) -> int:
    return int(round(x / 5.0) * 5)


def _set_met(row: dict, best_e1rm: Optional[float]) -> float:
    w, reps, dur = row["weight"], row["reps"], row["duration"]
    if w and w < 0:
        return MET_ASSISTED
    if w and reps:
        pct = w / best_e1rm if best_e1rm else 1.0      # weight relative to the lifter's own best
        return MET_HEAVY if pct >= 0.80 else MET_MODERATE if pct >= 0.60 else MET_LIGHT
    if w:
        return MET_MODERATE                            # loaded hold / carry
    if reps:
        return MET_BODYWEIGHT
    return MET_TIMED


def _rest_seconds(met: float) -> int:
    return 90 if met >= MET_HEAVY else 75 if met >= MET_MODERATE else 60


def estimate_calories(session_rows: list[dict], all_rows: list[dict], aliases: dict[str, str],
                      bodyweight_lb: Optional[float] = None,
                      start: Optional[datetime] = None) -> Optional[dict]:
    """Active kcal for one session from exercise type, load, reps and duration.

    Intensity per set comes from the lifter's own history: weight is compared to
    the best estimated 1RM (Epley) ever logged for that exercise.  Each set is
    allotted its working time (reps x 3 s, or the hold) plus a rest that grows
    with intensity.  If the session's wall-clock span is longer than the summed
    set time, the gap counts as light activity (MET 2).
    """
    if not session_rows:
        return None
    assumed = not bodyweight_lb
    lb = float(bodyweight_lb or DEFAULT_BODYWEIGHT_LB)
    kg = lb / LB_PER_KG

    best: dict[str, float] = {}
    for r in all_rows:
        if r["weight"] and r["weight"] > 0 and r["reps"]:
            n = resolve_exercise(r, aliases)
            best[n] = max(best.get(n, 0.0), r["weight"] * (1 + r["reps"] / 30))

    sess = sorted(session_rows, key=lambda r: (r["ts"], r["row"]))
    first_entry = sess[0]["entry"]
    per_ex: dict[str, float] = {}
    net = slot_total = first_alloc = 0.0
    n_sets = 0
    for r in sess:
        name = resolve_exercise(r, aliases)
        met = _set_met(r, best.get(name))
        active = r["reps"] * SEC_PER_REP if r["reps"] else (r["duration"] or 0)
        slot = (active + _rest_seconds(met)) * r["sets"]
        net += (met - 1) * slot
        per_ex[name] = per_ex.get(name, 0.0) + (met - 1) * slot
        slot_total += slot
        n_sets += r["sets"]
        if (first_entry and r["entry"] == first_entry) or (not first_entry and r is sess[0]):
            first_alloc += slot

    # A set's timestamp is when it was LOGGED (after doing it), so the first
    # entry's own time is added to the span between first and last log.
    # A recorded start replaces that guess.
    wall = ((sess[-1]["ts"] - start).total_seconds() if start
            else (sess[-1]["ts"] - sess[0]["ts"]).total_seconds() + first_alloc)
    duration = max(wall, slot_total)
    idle = duration - slot_total
    net += idle * (MET_IDLE - 1)

    kcal = net * kg / 3600.0
    ex_sum = sum(per_ex.values()) or 1.0
    by_exercise = sorted(
        ({"name": n, "kcal": _round5(kcal * v / ex_sum)} for n, v in per_ex.items()),
        key=lambda e: e["kcal"], reverse=True)
    return {
        "kcal": _round5(kcal),
        "low": _round5(kcal * (1 - BURN_RANGE)),
        "high": _round5(kcal * (1 + BURN_RANGE)),
        "minutes": max(1, int(round(duration / 60.0))),
        "n_exercises": len(per_ex),
        "n_sets": n_sets,
        "bodyweight_lb": round(lb),
        "assumed_bodyweight": assumed,
        "by_exercise": by_exercise,
    }


def todays_burn(rows: list[dict], aliases: dict[str, str], now: datetime,
                bodyweight_lb: Optional[float] = None,
               starts: Optional[dict] = None) -> Optional[dict]:
    """Active kcal summed over every session with a set today (home-screen deficit tile)."""
    todays = {_sid(r) for r in rows if r["ts"].date() == now.date()}
    if not todays:
        return None
    total = 0
    for sid in todays:
        est = estimate_calories([r for r in rows if _sid(r) == sid], rows, aliases, bodyweight_lb,
                                start=(starts or {}).get(sid))
        if est:
            total += est["kcal"]
    return {"kcal": total, "sessions": len(todays)}


def format_burn(est: dict) -> str:
    """Markdown block appended to the reply when the workout ends."""
    ex, st = est["n_exercises"], est["n_sets"]
    head = (f"🔥 **{BURN_MARKER}:** ~{est['kcal']} active kcal (est. {est['low']}–{est['high']}) · "
            f"{est['minutes']} min · {ex} exercise{'s' if ex != 1 else ''} · {st} set{'s' if st != 1 else ''}")
    lines = [head]
    if len(est["by_exercise"]) > 1:
        lines.append("By lift: " + " · ".join(f"{e['name']} {e['kcal']}" for e in est["by_exercise"]))
    basis = (f"Based on an assumed {est['bodyweight_lb']} lb. Log a weigh-in to tighten this."
             if est["assumed_bodyweight"] else f"Based on your {est['bodyweight_lb']} lb weigh-in.")
    lines.append(f"*{basis} Estimate from lift type, load and reps.*")   # the app renders *italic*, not _italic_
    return "\n\n".join(lines)


def build_snapshot(rows: list[dict], aliases: dict[str, str], now: datetime) -> str:
    """Compact per-exercise block injected into the prompt on workout turns."""
    stats = exercise_stats(rows, aliases, now)
    alias_by_canon: dict[str, list[str]] = {}
    for k, c in aliases.items():
        alias_by_canon.setdefault(c, []).append(k)

    if not stats and not aliases:
        return "No exercises logged yet — every exercise will be new."

    lines = []
    for name in sorted(stats, key=lambda n: stats[n]["last_ts"], reverse=True):
        s = stats[name]
        tag = {"weighted": "", "bodyweight": " (bodyweight)", "timed": " (timed)"}[s["kind"]]
        if s["assisted"]:
            tag = " (assisted: negative weight = lb of assistance; closer to 0 is better)"
        al = sorted(a for a in alias_by_canon.get(name, []) if a != name.lower())
        bits = [f"{name}{tag}" + (f" [aliases: {', '.join(al)}]" if al else "")]
        if s["working"] is not None:
            bits.append(f"working weight {_fmt_num(round(s['working'], 1))} lb")
        else:
            bits.append("working weight N/A")
        bits.append(f"PR {s['pr']} ({s['pr_date']})")
        if s["last_sets"]:
            bits.append(f"last session {s['last_date']}: {s['last_sets']} (top {s['last_top']})")
        else:
            bits.append("no prior session")
        if s["today_sets"]:
            bits.append(f"THIS SESSION: {s['today_sets']}")
        lines.append(" | ".join(bits))
    # Aliased names with no logged rows (e.g. after manual sheet edits)
    for canon in sorted(set(alias_by_canon) - set(stats)):
        lines.append(f"{canon} [aliases: {', '.join(sorted(alias_by_canon[canon]))}] | no sets logged")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Intent detection
# ---------------------------------------------------------------------------

# STRONG signals: set notation, rep/time counts, stat questions. These win over
# food signals so a mixed message still reaches workout mode (case C → split).
_STRONG_WORKOUT_RE = re.compile(
    r"\d+(?:\.\d+)?\s*[x×]\s*\d+"                       # 100 x 8, 8x3
    r"|\b\d+\s*(?:s|sec|secs|seconds)\b"                # 40s, 30 sec
    r"|\bsets?\s+of\b|\b\d+\s*reps?\b"                  # 3 sets of 12, 12 reps
    r"|\bworking\s+weight\b|\bprs?\b|\bpersonal\s+(?:best|record)\b",
    re.IGNORECASE,
)
# WEAK signals: general gym words. Food / end-of-workout signals override these
# ("post-workout meal", "done with my workout").
_WEAK_WORKOUT_RE = re.compile(
    r"\bworkouts?\b|\bexercis|\blift(?:ed|ing)?\b|\bgym\b|\btrain(?:ed|ing)\b",
    re.IGNORECASE,
)

# Cold-start vocabulary so "pushups 80" is recognised before any aliases exist.
# False positives are cheap: the prompt section tells the model to ignore it for food.
_COMMON_EXERCISE_RE = re.compile(
    r"\b(?:push[\s-]?ups?|pull[\s-]?ups?|chin[\s-]?ups?|sit[\s-]?ups?|squats?|deadlifts?"
    r"|bench(?:\s*press)?|overhead\s+press|pulldowns?|pull[\s-]?downs?|rows?\b(?=\s*\d)"
    r"|curls?|planks?|dead\s*hangs?|lunges?|dips?\b(?=\s*\d)|crunch(?:es)?|burpees?"
    r"|lateral\s+raises?|face\s+pulls?|tricep|bicep|hip\s+thrusts?|leg\s+press|kettlebell|dumbbell)\b",
    re.IGNORECASE,
)

# The user says the workout is over: "done with my workout", "workout's over",
# "finished at the gym", "leaving the gym".
_WORKOUT_OVER_RE = re.compile(
    r"\b(?:done|finished|wrapped(?:\s+up)?|over|through)\b[\w\s']{0,20}?\b(?:workout|gym|lifting|training|session)\b"
    r"|\b(?:workout|session|training|lifting)(?:'s|\s+is|\s+was)?\s+(?:done|over|finished|complete|wrapped)\b"
    r"|\b(?:end|ending|ended|stop|stopping|finish|finishing)\b[\w\s']{0,12}?\b(?:workout|gym|lifting|training|session)\b"
    r"|\bleaving\s+the\s+gym\b|\bthat'?s\s+a\s+wrap\b",
    re.IGNORECASE,
)


def workout_over_signal(text: str) -> bool:
    """The user says the workout is finished ("end workout", "done with my workout")."""
    return bool(_WORKOUT_OVER_RE.search(str(text or "")))


def has_digits(text: str) -> bool:
    return bool(re.search(r"\d", str(text or "")))
# Clear food intent: meal words, eating verbs, food units, macro questions.
_FOOD_RE = re.compile(
    r"\b(?:food\s+time|time\s+to\s+eat|time\s+for\s+(?:food|a\s+meal|lunch|dinner|breakfast|a\s+snack)"
    r"|break(?:ing)?\s+(?:my\s+|the\s+)?fast|post[\s-]?workout\s+(?:meal|shake|food|snack)"
    r"|breakfast|lunch|dinner|snack|meal|ate|eat|eating|drank|drinking"
    r"|protein|calories?|macros?|kcal)\b"
    r"|\b\d+(?:\.\d+)?\s*(?:oz|g|grams?|ml|cups?|tbsp|tsp|slices?|cal|kcal)\b",
    re.IGNORECASE,
)


_TIME_EDIT_RE = re.compile(
    r"\bstart\s*(?:time|timestamp)\b|\b(?:workout|session|gym|walk)\s+(?:actually\s+)?(?:started|began)\b"
    r"|\bstarted\s+(?:my\s+|the\s+)?(?:workout|session|walk)\b|\bstarting\b.*\bwalk\b"
    r"|\bi\s+(?:actually\s+)?started\b.*\d|\b\d+\s*min(?:ute)?s?\b.*\bwalk\b|\bwalk\s+(?:complete|completed|done|finished)\b", re.I)


def _mentions_alias(text: str, known_keys) -> bool:
    low = " " + re.sub(r"\s+", " ", re.sub(r"[^a-z\s-]", " ", str(text or "").lower())) + " "
    return any(k and f" {k} " in low for k in known_keys or ())


def strong_workout_signal(text: str, known_keys: set[str] | None = None) -> bool:
    t = str(text or "")
    return bool(_STRONG_WORKOUT_RE.search(t) or _COMMON_EXERCISE_RE.search(t)
                or _TIME_EDIT_RE.search(t) or _mentions_alias(t, known_keys))


def food_or_done_signal(text: str) -> bool:
    t = str(text or "")
    return bool(_WORKOUT_OVER_RE.search(t) or _FOOD_RE.search(t))


def looks_like_workout(text: str, known_keys: set[str] | None = None) -> bool:
    """Context-free check (no conversation state)."""
    if strong_workout_signal(text, known_keys):
        return True
    return bool(_WEAK_WORKOUT_RE.search(str(text or ""))) and not food_or_done_signal(text)


def is_workout_turn(text: str, known_keys: set[str] | None, prev_coach_mode: str,
                    prev_coach_ts: Optional[datetime], now: datetime,
                    gap_hours: float = SESSION_GAP_HOURS) -> bool:
    """Decide whether this message gets the workout prompt section.

    Priority:
      1. Strong workout signal (sets, reps, exercise names, stat questions) → yes.
         A mixed food+exercise message lands here on purpose (case C: split it).
      2. Clear food intent or "workout's over" → no.
      3. Weak gym words ("workout", "gym") → yes.
      4. Follow-up: the coach's LAST reply was a workout turn (logged a set,
         asked a name question, answered a workout question) within the
         session gap → yes. Covers "yes", "fix that", long corrections.
    """
    if strong_workout_signal(text, known_keys):
        return True
    if food_or_done_signal(text):
        return False
    if _WEAK_WORKOUT_RE.search(str(text or "")):
        return True
    return (prev_coach_mode == "workout" and prev_coach_ts is not None
            and (now - prev_coach_ts) <= timedelta(hours=gap_hours))


# ---------------------------------------------------------------------------
# Directive parsing
# ---------------------------------------------------------------------------

_FENCED_OBJ_RE = re.compile(r"```[a-zA-Z]*\s*(\{[\s\S]*?\})\s*```")
_VALID_ACTIONS = {"log", "replace_last", "delete_last", "remap", "set_start"}


def parse_workout_directive(raw: str) -> Optional[dict]:
    """Find the {"workout_action": ...} object in the model response.

    Returns {"action": str, "entries": [{"exercise", "raw", "sets", "remap"}]},
    or {"error": str} when a workout block is present but unusable (so the
    caller can tell the user nothing was saved), or None when there's no block.
    A "remap" action only re-points aliases, so its entries carry no sets.
    """
    candidates = [m.group(1) for m in _FENCED_OBJ_RE.finditer(raw or "")]
    # Unfenced fallback: a bare object on its own lines
    candidates += re.findall(r"(?m)^\s*(\{[^\n]*\"workout_action\"[\s\S]*?\})\s*$", raw or "")
    for c in candidates:
        try:
            obj = json.loads(c)
        except Exception:
            continue
        if not isinstance(obj, dict) or "workout_action" not in obj:
            continue
        action = str(obj.get("workout_action", "")).strip().lower()
        if action not in _VALID_ACTIONS:
            return {"error": f"unknown workout action '{action}'"}
        if action == "set_start":
            return {"action": action, "entries": [], "time": obj.get("time"),
                    "minutes_ago": obj.get("minutes_ago")}
        entries = []
        for e in obj.get("entries") or []:
            if not isinstance(e, dict):
                continue
            exercise = str(e.get("exercise", "")).strip()
            raw_phrase = str(e.get("raw", "") or exercise).strip()
            if action == "remap":
                if exercise and alias_key(raw_phrase):
                    entries.append({"exercise": exercise, "raw": raw_phrase, "sets": [], "remap": True})
                continue
            try:
                exp = expand_sets(e.get("sets") or [])
            except IncompleteSetError:
                return {"error": "a set was missing its reps (or time)"}
            if not exp:
                continue
            # A "log" goes through stage_changes() instead, which asks the user.
            if (action != "log" and is_assisted_name(exercise)
                    and any(w is None for w, _, _ in exp)):
                return {"error": "an assisted set was missing its assistance weight (use 0 for none)"}
            entries.append({
                "exercise": exercise,
                "raw": raw_phrase,
                "sets": exp,
                "remap": bool(e.get("remap")) and bool(exercise),
                "keep": bool(e.get("keep_exercise")),
                "starting": bool(e.get("starting")),
            })
        if action != "delete_last" and not entries:
            return {"error": "no valid sets were found"}
        return {"action": action, "entries": entries}
    if "workout_action" in (raw or ""):
        return {"error": "the workout data couldn't be read"}
    return None


def remap_pairs(entries: list[dict], aliases: dict[str, str]) -> dict[str, str]:
    """{alias_key: new canonical} for remap-flagged entries whose mapping changes.

    Remapping is retroactive by design: every past row typed with that phrase
    resolves to the new exercise at read time.
    """
    out = {}
    for e in entries:
        if not e.get("remap"):
            continue
        key = alias_key(e["raw"])
        if key and aliases.get(key) != e["exercise"]:
            out[key] = e["exercise"]
    return out


def _message_numbers(text: str) -> set[float]:
    """Every number the user typed (plus ×60, so "2 min" also covers 120 s)."""
    nums = set()
    for m in re.findall(r"\d+(?:\.\d+)?", str(text or "")):
        n = float(m)
        nums.update({round(n, 2), round(n * 60, 2)})
    return nums


def _set_numbers(weight, reps, duration) -> list[float]:
    vals = [abs(weight) if weight else None, reps, duration]
    return [round(float(v), 2) for v in vals if v]


def split_repeats(entries: list[dict], session_rows: list[dict], aliases: dict[str, str],
                  text: str) -> tuple[list[dict], list[str]]:
    """Drop sets the coach re-sent that are already saved in this session.

    A set is a repeat when the same exercise already has a row with identical
    weight/reps/duration in the current session AND the user's message doesn't
    state those numbers.  A set the user actually typed ("120 x 8" again) is
    never dropped, so deliberate repeats still log.

    Returns (entries with only the fresh sets, names of exercises that lost sets).
    """
    typed = _message_numbers(text)
    have: dict[str, set] = {}
    for r in session_rows:
        have.setdefault(resolve_exercise(r, aliases), set()).add((r["weight"] or None, r["reps"], r["duration"]))

    kept, skipped = [], []
    for e in entries:
        canon = resolve_canonical(e["raw"], e["exercise"], aliases)
        existing = have.get(canon, set())
        fresh = [s for s in e["sets"]
                 if (s[0] or None, *s[1:]) not in existing or all(n in typed for n in _set_numbers(*s))]
        if len(fresh) < len(e["sets"]) and canon not in skipped:
            skipped.append(canon)
        if fresh:
            kept.append({**e, "sets": fresh})
    return kept, skipped


def _weight_cell(weight: Optional[float], canon: str):
    """Sheet value for a weight.  0 is written as 0 on an assisted machine (no
    assistance is a real value); elsewhere a zero/absent weight stays blank."""
    # Assisted: 0 = no assistance.  A missing weight only gets this far after
    # the user chose to keep the set on the assisted exercise (stage_changes).
    if is_assisted_name(canon) and not weight:
        return 0
    if not weight:
        return ""
    return int(weight) if float(weight).is_integer() else weight


# ---------------------------------------------------------------------------
# Stage changes: assisted -> bodyweight -> weighted
# ---------------------------------------------------------------------------

STAGES = ("assisted", "bodyweight", "weighted")
_STAGE_PREFIX = re.compile(r"^(assisted|weighted)\s+", re.I)


def base_name(name: str) -> str:
    """"Assisted Dip" / "Weighted Dip" -> "Dip"."""
    return _STAGE_PREFIX.sub("", str(name or "").strip())


def stage_name(name: str, stage: str) -> str:
    """The exercise name for `name` done at another stage."""
    base = base_name(name)
    return base if stage == "bodyweight" else f"{stage.title()} {base}"


def exercise_stage(name: str, ex_rows: list[dict]) -> Optional[str]:
    """Which stage an existing exercise is tracked at, or None (new / timed / mixed)."""
    low = str(name or "").strip().lower()
    if low.startswith("assisted"):
        return "assisted"
    if low.startswith("weighted"):
        return "weighted"
    rep_rows = [r for r in ex_rows if r["reps"]]
    if not rep_rows:
        return None
    if _assisted(rep_rows):
        return "assisted"
    if any((r["weight"] or 0) > 0 for r in rep_rows):
        return "weighted"
    if all(r["weight"] is None for r in rep_rows):
        return "bodyweight"
    return None


def set_stage(weight: Optional[float], ex_stage: str) -> str:
    if weight is None:
        return "bodyweight"
    if weight < 0:
        return "assisted"
    if weight == 0:      # 0 on the assisted machine is still the assisted exercise
        return "assisted" if ex_stage == "assisted" else "bodyweight"
    return "weighted"


def _last_weight_text(ex_rows: list[dict]) -> Optional[str]:
    weighted = [r for r in ex_rows if r["weight"] is not None and r["reps"]]
    if not weighted:
        return None
    r = max(weighted, key=lambda r: r["ts"])
    w = r["weight"]
    load = "no assist" if w == 0 else f"{_fmt_num(abs(w))} lb assist" if w < 0 else f"{_fmt_num(w)} lb"
    return f"{load} × {r['reps']} on {r['ts']:%b} {r['ts'].day}"


def stage_changes(entries: list[dict], rows: list[dict],
                  aliases: dict[str, str]) -> tuple[list[dict], list[dict]]:
    """Hold back entries whose sets move an exercise UP a stage.

    Assisted Dip logged with no weight (or a positive one), or a bodyweight
    exercise logged with added weight, is probably a new exercise ("Dip",
    "Weighted Dip"), so it is not saved; the user is asked instead.  An entry
    carrying keep=True (the user said to keep it) is saved as is.

    Returns (entries to save, suggestions).
    """
    by_ex: dict[str, list[dict]] = {}
    for r in rows:
        by_ex.setdefault(resolve_exercise(r, aliases), []).append(r)

    kept, held = [], []
    for e in entries:
        canon = resolve_canonical(e["raw"], e["exercise"], aliases)
        ex_rows = by_ex.get(canon, [])
        cur = exercise_stage(canon, ex_rows)
        if e.get("keep") or cur is None:
            kept.append(e)
            continue
        ups = [set_stage(w, cur) for w, reps, _ in e["sets"] if reps]
        ups = [st for st in ups if STAGES.index(st) > STAGES.index(cur)]
        if not ups:
            kept.append(e)
            continue
        to = max(ups, key=STAGES.index)
        held.append({
            "exercise": canon, "from": cur, "to": to, "suggest": stage_name(canon, to),
            "sets": ", ".join(fmt_set({"weight": w, "reps": r, "duration": d, "sets": 1})
                              for w, r, d in e["sets"]),
            "last": _last_weight_text(ex_rows),
            "raw": e["raw"],
        })
    return kept, held


def stage_notice(held: list[dict]) -> str:
    """Chat text asking the user about held entries (also read by the coach next turn)."""
    parts = []
    for h in held:
        what = "with no assistance weight" if h["to"] == "bodyweight" else "with added weight"
        last = f" (last logged: {h['last']})" if h["last"] else ""
        keep = ("tell me the assistance (0 if none) to keep it as"
                if h["from"] == "assisted" and h["to"] == "bodyweight" else "say **keep** to log it as")
        parts.append(
            f"🆕 **New exercise?** Not saved yet: {h['sets']} for **{h['exercise']}** {what}{last}. "
            f"Looks like you've moved up to {h['to']}. Reply **new exercise** to start tracking "
            f"**{h['suggest']}**, or {keep} {h['exercise']}.")
    return "\n\n" + "\n\n".join(parts)


def build_rows(entries: list[dict], aliases: dict[str, str], ts: str,
               session: str, entry_id: str) -> tuple[list[list], list[dict]]:
    """Directive entries -> (sheet rows, per-entry summary).

    The summary carries the resolved canonical name so the caller can add any
    new alias rows and report what was logged.
    """
    sheet_rows, summary = [], []
    for e in entries:
        canon = resolve_canonical(e["raw"], e["exercise"], aliases)
        for weight, reps, duration, count in collapse_sets(e["sets"]):
            sheet_rows.append([
                ts, session, entry_id, canon, e["raw"],
                _weight_cell(weight, canon),
                reps or "", duration or "", count,
            ])
        summary.append({"exercise": canon, "raw": e["raw"], "sets": len(e["sets"])})
    return sheet_rows, summary


def new_alias_rows(summary: list[dict], aliases: dict[str, str], today: str) -> list[list]:
    """Alias rows to append so both the raw phrase and the canonical name map."""
    out, seen = [], set(aliases)
    for s in summary:
        for k in (alias_key(s["raw"]), alias_key(s["exercise"])):
            if k and k not in seen:
                out.append([k, s["exercise"], today])
                seen.add(k)
    return out


# ---------------------------------------------------------------------------
# Prompt section
# ---------------------------------------------------------------------------

def build_workout_prompt(snapshot: str, known_names: list[str]) -> str:
    names = ", ".join(sorted(known_names)) or "(none yet)"
    return f"""

### WORKOUT MODE (this turn may be workout-related — read carefully)
This message looks like it may be about exercise. Decide which case applies:

A) FOOD log or food question → IGNORE this entire WORKOUT MODE section and respond with the normal food rules above.

B) WORKOUT log, workout correction/deletion, an answer to your earlier exercise-name question, or a workout question →
   follow the rules below and OVERRIDE the food response format: NO food item table, NO Cals/Protein/Density totals line,
   NO food-log JSON array this turn.

C) The message contains BOTH food and exercise → log NOTHING (no JSON of either kind). Briefly ask the user to send the
   food and the workout as separate messages.

If the user says the workout is over ("done with my workout", "leaving the gym") or that it's food time
("time to eat", "breaking my fast"), the workout is finished: respond to that briefly and treat what follows as food.

#### Known exercises (canonical names): {names}

#### WORKOUT HISTORY (server-computed — quote these numbers exactly; never calculate stats yourself)
{snapshot}

#### Parsing rules
- Notation is always weight x reps x sets. "lat pulldowns 100 x 8 x 3" = 3 sets of 8 reps at 100 lb.
- "8 x 3" with no weight = 3 sets of 8 reps, bodyweight. A bare number ("pushups 80") = ONE set of that many reps.
- Times: "dead hang 40s, 35s, 30s" = three timed sets. Convert minutes to seconds (2 min = 120).
- Weights are always lbs. Bodyweight exercises have no weight — omit the weight field.
- A set has reps OR duration_sec, never both.
- SLASH LISTS ("50/45/50") = one value PER SET, in order — never a sum, never a single huge set.
  Decide from the exercise type and WORKOUT HISTORY whether the values are weights or reps:
    • bodyweight exercise ("pushups 20/15/12") → reps per set: 20, 15, 12.
    • weighted or assisted exercise whose values sit in its usual weight range ("assisted dips 50/45/50") →
      weight per set.
    • per-set pairs ("bench 135x8/145x6/155x4") → weight×reps per set.
    • "50/45/50 x 8" → those weights, 8 reps each.
  If you genuinely can't tell whether the numbers are weights or reps → ask, and emit no JSON.
- EVERY set needs reps or a time. If the user gave weights but no reps ("assisted dips 50/45/50"), do NOT log:
  restate what you understood and ask for the reps ("Got 3 sets at 50/45/50 lb assist — how many reps each?").
  When they answer, log the complete sets. Never guess reps and never send a set without reps/duration.
- ASSISTED machines (assisted dip, assisted pull-up): weight = NEGATIVE assistance — "50 lb assist" → "weight": -50.
  The canonical name starts with "Assisted" (Assisted Dip, Assisted Pull-up) — a separate exercise from the
  unassisted one. In replies always say "50 lb assist", never "-50". Less assistance (closer to 0) = progress;
  the PR is the LEAST assistance. EVERY assisted set must carry a weight: no assistance ("0 assist",
  "no assist", "unassisted on the assisted machine") → "weight": 0 — never omit it.
  If the user didn't say how much assistance, ask before logging.
- STAGE CHANGES (assisted → bodyweight → weighted) are NEW exercises: "Assisted Dip" → "Dip" → "Weighted Dip".
  Check the exercise's history above (assisted tag, bodyweight tag, its last weight) against what the user just did:
    • an Assisted exercise logged with reps only, no assistance mentioned → they may have done it off the machine;
    • an Assisted exercise logged with ADDED weight (a belt/dumbbell, a positive number) → weighted;
    • a bodyweight exercise logged with added weight → weighted.
  Then do NOT log. Congratulate the progression briefly, then ask one question, naming the new exercise:
  "Start tracking these as a new exercise, Dip? Or keep them under Assisted Dip (with 0 assist)?"
  The server holds such sets back and asks the same thing, so a JSON block here only gets them held.
  On the answer:
    • new exercise → log under the new name, "raw" = the user's phrase WITHOUT "assisted" (e.g. "dips"), and
      say "New exercise: Dip". Never remap — the old exercise's history stays where it is.
    • keep → log under the existing exercise with "keep_exercise": true on the entry (an assisted set with no
      assistance gets "weight": 0).
  Going DOWN a stage (a weighted lift with reps only, more assistance) is not a new exercise — the normal rules apply.
- Sets are logged as happening now. Only the workout START TIME can be changed (see Times).

#### Times (the app manages them)
- The app records when the workout started from the user's messages, and moves it earlier by itself when a finished
  walk shows it began before that. Never comment on this and never tell the user when to send a message.
- "Starting 20 min walk" (about to do it) → log it now and add "starting": true to the entry.
  "Just completed 20 min walk", or a walk with no wording either way → a normal log, no "starting".
- When they later report finishing a walk that was logged as starting, send a normal log with the final time; the
  server updates that walk and does not add a second one.
- The user corrects the start ("I started at 6:35", "update the start to 30 min ago") → emit ONLY
  {{"workout_action": "set_start", "time": "06:35"}} (24-hour) or {{"workout_action": "set_start", "minutes_ago": 30}}
  in the same fenced json form. The app confirms the new time itself. NEVER say a time was changed without this block.
- Never write a calorie-burn summary, "Workout burn", "By lift" or "Based on your … weigh-in" lines. Only the app does.

#### Exercise names
- Canonical names are Title Case, singular: "Lat Pulldown", "Push-up", "Dead Hang", "Incline Dumbbell Press".
- If the user's phrasing clearly matches a known exercise or alias (wording differences only, e.g. "pushups" vs
  "floor pushups"), use that canonical name.
- Different equipment (dumbbell vs barbell), angle (incline vs flat) or grip (wide vs close) = DIFFERENT exercises.
- If it PLAUSIBLY matches a known exercise but you are NOT sure → do NOT log. Ask one short question
  ("Is 'cable pulldown' your Lat Pulldown, or a new exercise?") and emit no JSON. When the user answers, log it then
  using the numbers from their earlier message, with "raw" set to their ORIGINAL phrase.
- If it matches nothing known → log it immediately as a new exercise and say so: "New exercise: Face Pull".
- The server maps "raw" through the alias list, so the alias list wins over the "exercise" name you send. Two ways to
  change what gets saved:
  1) ONE-OFF VARIANT — the user says a known phrase means a different exercise just this time
     ("pulldown" is normally Lat Pulldown, but today it was close-grip): set "raw" to the specific phrase that
     distinguishes it ("close grip pulldown") and "exercise" to the variant's name. Do NOT set remap.
  2) PERMANENT REMAP — the user says a mapping is WRONG and that phrase should ALWAYS mean another exercise
     ("cable pulldown isn't my lat pulldown, it's its own exercise"): add "remap": true to the entry, with "raw" =
     that phrase and "exercise" = the correct name. If there are no new sets to log, use workout_action "remap"
     with entries [{{"exercise": "Cable Pulldown", "raw": "cable pulldown"}}]. Remapping also moves every PAST log
     typed with that phrase — tell the user that in your reply ("Remapped 'cable pulldown' → Cable Pulldown,
     including past logs."). Only remap on an explicit user correction, never on your own initiative.

#### Response style for a logged set
- One short acknowledgement of what was logged, then compare to the LAST SESSION numbers above
  (e.g. "Up 10 lb from last time 💪", "Same as last session — 100×8"). If there is no prior session, say it's the first one.
- If the new top set beats the PR listed above, celebrate it as a new PR 🏆.
- 1–3 sentences total. No tables, no headers.

#### Answering questions
- "Working weight" = the working weight value above (avg top set, last 3 sessions). For bodyweight or timed
  exercises it does not apply — say so, and offer their PR / last session instead. For assisted exercises phrase
  it as assistance ("working assistance ≈ 48 lb").
- PRs and "what did I do last time" come straight from the history above. If an exercise isn't listed, say there's no data.

#### Never re-send saved sets (CRITICAL)
- Every set listed under THIS SESSION in the WORKOUT HISTORY above is ALREADY SAVED. A JSON block may contain ONLY sets
  the user stated in THEIR LATEST MESSAGE — never copy sets from THIS SESSION, from earlier messages, or from your own
  earlier replies into a new block.
- These messages contain no new sets, so emit NO "log" block for them: "end workout" / "done", "track that separately",
  renaming or merging an exercise, thanks, questions, suggestions, chit-chat.
  • "Track that separately" / "that's its own exercise" → workout_action "remap" with entries [{{"exercise": ..., "raw": ...}}]
    and NO sets. Do not re-log anything.
  • "End workout" → just reply with a short wrap-up; no JSON at all.
- The server drops any repeated set the user's message doesn't state, so re-sending only causes a confusing
  "Already logged" notice.

#### Corrections
- "That was actually 110" / "fix that" → workout_action "replace_last" with the FULL corrected entry (all sets).
- "Scratch that" / "delete that" → workout_action "delete_last" with an empty entries list.
- Only the most recent workout message can be fixed or deleted.

#### JSON directive (append at the very end of the response, ONLY when logging/fixing/deleting)
```json
{{"workout_action": "log", "entries": [{{"exercise": "Lat Pulldown", "raw": "lat pulldowns", "sets": [{{"weight": 100, "reps": 8, "count": 3}}]}}]}}
```
- workout_action: "log" | "replace_last" | "delete_last" | "remap" | "set_start".
- Optional per-entry "remap": true — ONLY for a permanent remap the user explicitly asked for (see Exercise names).
- Optional per-entry "keep_exercise": true — ONLY after the user chose "keep" for a stage change (see STAGE CHANGES).
- One entry per exercise in the message. "raw" = the user's exercise phrase without the numbers.
- sets: list of {{"weight"?, "reps"?, "duration_sec"?, "count"?}}. Use count for repeated identical sets;
  list differing sets separately: [{{"weight":100,"reps":8}}, {{"weight":110,"reps":6}}].
- Timed example: {{"exercise": "Dead Hang", "raw": "dead hang", "sets": [{{"duration_sec": 40}}, {{"duration_sec": 35}}]}}
- Assisted example ("assisted dips 50/45/50 x 8"): {{"exercise": "Assisted Dip", "raw": "assisted dips",
  "sets": [{{"weight": -50, "reps": 8}}, {{"weight": -45, "reps": 8}}, {{"weight": -50, "reps": 8}}]}}
- Never emit this block for questions, or while waiting for an exercise-name confirmation.
"""
