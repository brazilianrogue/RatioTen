"""RatioTen – FastAPI backend.

Replaces Streamlit entirely.  All business logic (scoring, sheets, persona)
is unchanged — only the serving layer is new.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import gspread
import pandas as pd
from fastapi import Body, FastAPI, Form, HTTPException, Query, UploadFile, File
from pydantic import BaseModel
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from google import genai

import persona
import reactions
import workouts
from constants import (
    DEFAULT_MODE,
    DEFAULT_USER,
    EASTERN,
    MODE_BULK,
    MODE_CUT,
    PRIMARY_MODEL,
    SECONDARY_MODEL,
    STABLE_MODEL,
    USER_CONFIGS,
    WS_CHAT_HISTORY,
    WS_WORKOUT_STARTS,
    START_HEADERS,
    SESSION_GAP_HOURS,
    LIVE_SESSION_MINUTES,
    WS_WEIGHT_LOGS,
    WS_FASTING_SCHEDULE,
    WS_USER_GOALS,
    WS_CUSTOM_INSTRUCTIONS,
    WS_PLANNED_MEAL,
    WS_WORKOUT_LOGS,
    WS_EXERCISE_ALIASES,
    WORKOUT_HEADERS,
    ALIAS_HEADERS,
)
from scoring import (
    calculate_logging_streak,
    calculate_plan_effectiveness,
    compute_dynamic_protein_floor,
    compute_eating_hours,
    sync_plan_effectiveness_logs,
)

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# App & static files
# ---------------------------------------------------------------------------
app = FastAPI(title="RatioTen")

STATIC_DIR = Path("static")
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory="static"), name="static")

# ---------------------------------------------------------------------------
# Simple TTL in-memory cache  (replaces @st.cache_data)
# ---------------------------------------------------------------------------
_cache: dict[str, tuple] = {}  # key → (value, expires_at)


def _cached(key: str, ttl: int, fn, empty_ttl: int = 0):
    """Cache fn() for ttl seconds.  If the result is falsy and empty_ttl > 0,
    use empty_ttl instead so transient failures retry quickly."""
    entry = _cache.get(key)
    if entry and entry[1] > time.time():
        return entry[0]
    val = fn()
    actual_ttl = (empty_ttl if (empty_ttl and not val) else ttl)
    _cache[key] = (val, time.time() + actual_ttl)
    return val


def _invalidate(key: str):
    _cache.pop(key, None)


# ---------------------------------------------------------------------------
# Shared clients (created once at startup)
# ---------------------------------------------------------------------------
_gc: gspread.Client | None = None
_sh_cache: dict[str, gspread.Spreadsheet] = {}  # user_id → Spreadsheet
_gemini: genai.Client | None = None


def _get_sh(user_id: str = DEFAULT_USER) -> gspread.Spreadsheet:
    global _gc, _sh_cache
    if user_id not in _sh_cache:
        if _gc is None:
            creds = json.loads(os.environ["GCP_SERVICE_ACCOUNT_JSON"])
            _gc = gspread.service_account_from_dict(creds)
        spreadsheet_name = USER_CONFIGS.get(user_id, USER_CONFIGS[DEFAULT_USER])["spreadsheet"]
        _sh_cache[user_id] = _gc.open(spreadsheet_name)
    return _sh_cache[user_id]


def _get_gemini():
    global _gemini
    if _gemini is None:
        _gemini = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    return _gemini


# ---------------------------------------------------------------------------
# Sheet helpers  (ported 1-to-1 from app.py, st.cache_data → _cached)
# ---------------------------------------------------------------------------

def _default_day(start: str | None, end: str | None) -> dict:
    return {"start": start, "end": end, "protein_override": None, "calorie_override": None}


DEFAULT_SCHEDULE = {
    "Monday":    _default_day(None,    None),
    "Tuesday":   _default_day("12:00", "18:00"),
    "Wednesday": _default_day("12:00", "18:00"),
    "Thursday":  _default_day("12:00", "18:00"),
    "Friday":    _default_day("18:00", "19:00"),
    "Saturday":  _default_day("12:00", "18:00"),
    "Sunday":    _default_day("12:00", "18:00"),
}
DEFAULT_GOALS = {"calories": 1500, "protein": 150, "mode": DEFAULT_MODE}


def _parse_override(raw) -> float | None:
    s = str(raw).strip()
    if not s or s.lower() in ["skip", "none"]:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _read_fasting_schedule(user_id: str = DEFAULT_USER) -> dict:
    try:
        sh = _get_sh(user_id)
        try:
            ws = sh.worksheet(WS_FASTING_SCHEDULE)
        except gspread.WorksheetNotFound:
            ws = sh.add_worksheet(title=WS_FASTING_SCHEDULE, rows="10", cols="5")
            ws.append_row(["DayOfWeek", "WindowStart", "WindowEnd", "ProteinFloorOverride", "CalorieLidOverride"])
            for day, t in DEFAULT_SCHEDULE.items():
                ws.append_row([day, t["start"] or "Skip", t["end"] or "Skip", "", ""])
            return DEFAULT_SCHEDULE
        data = ws.get_all_records()
        if not data:
            return DEFAULT_SCHEDULE
        sched: dict = {}
        for row in data:
            day = row.get("DayOfWeek")
            start = str(row.get("WindowStart", "")).strip()
            end = str(row.get("WindowEnd", "")).strip()
            if start.lower() in ["skip", "none", ""]:
                start = None
            if end.lower() in ["skip", "none", ""]:
                end = None
            sched[day] = {
                "start": start,
                "end": end,
                "protein_override": _parse_override(row.get("ProteinFloorOverride", "")),
                "calorie_override": _parse_override(row.get("CalorieLidOverride", "")),
            }
        return sched
    except Exception:
        return DEFAULT_SCHEDULE


def _read_user_goals(user_id: str = DEFAULT_USER) -> dict:
    try:
        sh = _get_sh(user_id)
        try:
            ws = sh.worksheet(WS_USER_GOALS)
        except gspread.WorksheetNotFound:
            ws = sh.add_worksheet(title=WS_USER_GOALS, rows="10", cols="2")
            ws.append_row(["Metric", "Value"])
            ws.append_row(["Calories", DEFAULT_GOALS["calories"]])
            ws.append_row(["Protein", DEFAULT_GOALS["protein"]])
            return DEFAULT_GOALS.copy()
        data = ws.get_all_records()
        if not data:
            return DEFAULT_GOALS.copy()
        goals = DEFAULT_GOALS.copy()
        for row in data:
            m = str(row.get("Metric", "")).strip().lower()
            v = row.get("Value", 0)
            if m == "calories":
                goals["calories"] = int(v)
            elif m == "protein":
                goals["protein"] = int(v)
            elif m == "mode":
                goals["mode"] = str(v).strip().lower() if v else DEFAULT_MODE
        # Validate mode value
        if goals["mode"] not in (MODE_CUT, MODE_BULK):
            goals["mode"] = DEFAULT_MODE
        return goals
    except Exception:
        return DEFAULT_GOALS.copy()


def _read_custom_instructions(user_id: str = DEFAULT_USER) -> str:
    try:
        sh = _get_sh(user_id)
        try:
            ws = sh.worksheet(WS_CUSTOM_INSTRUCTIONS)
        except gspread.WorksheetNotFound:
            ws = sh.add_worksheet(title=WS_CUSTOM_INSTRUCTIONS, rows="100", cols="2")
            ws.append_row(["Label", "Instructions"])
            return ""
        data = ws.get_all_values()
        if len(data) <= 1:
            return ""
        parts = []
        for row in data[1:]:
            if len(row) >= 2 and str(row[1]).strip():
                parts.append(f"### {row[0]}\n{row[1]}")
        return "\n\n".join(parts)
    except Exception:
        return ""


def _read_lowest_weight(user_id: str = DEFAULT_USER) -> Optional[float]:
    try:
        sh = _get_sh(user_id)
        try:
            ws = sh.worksheet(WS_WEIGHT_LOGS)
        except gspread.WorksheetNotFound:
            return None
        data = ws.get_all_records()
        if not data:
            return None
        weights = [float(r.get("Weight (lbs)", 999)) for r in data if r.get("Weight (lbs)")]
        return min(weights) if weights else None
    except Exception:
        return None


def _parse_weight_date(val: str) -> Optional[str]:
    """Parse a weight log timestamp into a YYYY-MM-DD string, or None on failure."""
    from datetime import datetime as _dt
    s = str(val).strip()
    for fmt in (
        "%m/%d/%Y %H:%M:%S",   # Google Sheets default: 3/18/2026 14:30:00
        "%m/%d/%Y %I:%M:%S %p",# 12-hour with AM/PM:   3/18/2026 2:30:00 PM
        "%m/%d/%Y %H:%M",      # without seconds:      3/18/2026 14:30
        "%m/%d/%Y",            # date only
        "%Y-%m-%d %H:%M:%S",   # ISO with seconds
        "%Y-%m-%dT%H:%M:%S",   # ISO with T separator
        "%Y-%m-%d",            # ISO date only
    ):
        try:
            return _dt.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return None


def _read_weight_history(user_id: str = DEFAULT_USER) -> list:
    """Returns up to 30 daily weight entries (one per day, lowest reading), oldest first."""
    try:
        sh = _get_sh(user_id)
        try:
            ws = sh.worksheet(WS_WEIGHT_LOGS)
        except gspread.WorksheetNotFound:
            return []
        data = ws.get_all_records()
        if not data:
            log.warning("_read_weight_history: worksheet '%s' is empty", WS_WEIGHT_LOGS)
            return []
        log.info("_read_weight_history: %d rows, columns: %s", len(data), list(data[0].keys()))
        daily: dict = {}  # date_str -> lowest weight seen that day
        skipped_ts, skipped_col = 0, 0
        first_bad_ts = None
        for r in data:
            ts_val     = r.get("Timestamp") or r.get("Date") or r.get("date") or ""
            weight_val = r.get("Weight (lbs)")
            if not ts_val or not weight_val:
                skipped_col += 1
                continue
            try:
                weight   = float(weight_val)
                date_key = _parse_weight_date(ts_val)
                if not date_key:
                    if first_bad_ts is None:
                        first_bad_ts = ts_val
                    skipped_ts += 1
                    continue
                if date_key not in daily or weight < daily[date_key]:
                    daily[date_key] = weight
            except (ValueError, TypeError):
                skipped_col += 1
        if skipped_ts:
            log.warning("_read_weight_history: %d rows skipped — timestamp unparseable (first: %r)",
                        skipped_ts, first_bad_ts)
        if skipped_col:
            log.warning("_read_weight_history: %d rows skipped — missing/invalid column data", skipped_col)
        log.info("_read_weight_history: parsed %d unique days from %d rows", len(daily), len(data))
        entries = sorted(
            [{"date": d, "weight": w} for d, w in daily.items()],
            key=lambda x: x["date"],
        )
        return entries[-30:]
    except Exception as e:
        log.warning("_read_weight_history failed: %s", e)
        return []


def _read_today_logs(user_id: str = DEFAULT_USER) -> list:
    try:
        sh = _get_sh(user_id)
        ws = sh.sheet1
        values = ws.get_all_values()
        if len(values) <= 1:
            return []
        now = datetime.now(EASTERN)
        today_key = now.strftime("%Y-%m-%d")
        result = []
        for row in values[1:]:
            if not row or len(row) < 2:
                continue
            try:
                ts = datetime.strptime(str(row[0]), "%Y-%m-%d %H:%M:%S")
                if ts.strftime("%Y-%m-%d") != today_key:
                    continue
                result.append({
                    "timestamp": ts,
                    "item":      str(row[1]),
                    "calories":  int(float(row[2])) if len(row) > 2 and row[2] else 0,
                    "protein":   int(float(row[3])) if len(row) > 3 and row[3] else 0,
                    "density":   str(row[4]).strip() if len(row) > 4 and row[4] else "0.0%",
                    "emoji":     str(row[6]).strip() if len(row) > 6 and row[6] else "🍽️",
                })
            except Exception:
                continue
        return result
    except Exception:
        return []


def _read_daily_calories(user_id: str = DEFAULT_USER) -> dict:
    """{date: calories logged} over the whole food log, for the logging streak."""
    try:
        values = _get_sh(user_id).sheet1.get_all_values()
    except Exception:
        return {}
    totals: dict = {}
    for row in values[1:]:
        try:
            day = datetime.strptime(str(row[0]), "%Y-%m-%d %H:%M:%S").date()
            totals[day] = totals.get(day, 0) + int(float(row[2] or 0))
        except Exception:
            continue
    return totals


def _read_trailing_7_days(user_id: str = DEFAULT_USER) -> list[dict]:
    """Returns a list of {date, calories, protein, density} dicts, newest first."""
    try:
        sh = _get_sh(user_id)
        ws = sh.sheet1
        values = ws.get_all_values()
        if len(values) <= 1:
            return []
        cutoff = (datetime.now(EASTERN) - timedelta(days=7)).date()
        rows_by_date: dict = {}
        for row in values[1:]:
            if len(row) < 3:
                continue
            try:
                dt = datetime.strptime(str(row[0]), "%Y-%m-%d %H:%M:%S").date()
                if dt < cutoff:
                    continue
                key = dt.strftime("%Y-%m-%d")
                if key not in rows_by_date:
                    rows_by_date[key] = {"calories": 0, "protein": 0}
                rows_by_date[key]["calories"] += int(float(row[2])) if row[2] else 0
                rows_by_date[key]["protein"]  += int(float(row[3])) if len(row) > 3 and row[3] else 0
            except Exception:
                continue
        result = []
        for date_str, totals in sorted(rows_by_date.items(), reverse=True):
            cal = totals["calories"]
            prot = totals["protein"]
            density = f"{(prot / cal * 100):.1f}%" if cal else "0.0%"
            result.append({"date": date_str, "calories": cal, "protein": prot, "density": density})
        return result
    except Exception:
        return []


def _read_logs_history(days: int = 10, user_id: str = DEFAULT_USER) -> dict:
    """Returns {date_str: [log_entry, ...]} for the past `days` days (excluding today)."""
    try:
        sh = _get_sh(user_id)
        ws = sh.sheet1
        values = ws.get_all_values()
        if len(values) <= 1:
            return {}
        now = datetime.now(EASTERN)
        today_key = now.strftime("%Y-%m-%d")
        cutoff = (now - timedelta(days=days)).date()
        result: dict = {}
        for row in values[1:]:
            if len(row) < 2:
                continue
            try:
                ts = datetime.strptime(str(row[0]), "%Y-%m-%d %H:%M:%S")
                dt = ts.date()
                if dt < cutoff:
                    continue
                key = dt.strftime("%Y-%m-%d")
                if key == today_key:
                    continue
                if key not in result:
                    result[key] = []
                result[key].append({
                    "timestamp": ts.strftime("%H:%M"),
                    "item":      str(row[1]),
                    "calories":  int(float(row[2])) if len(row) > 2 and row[2] else 0,
                    "protein":   int(float(row[3])) if len(row) > 3 and row[3] else 0,
                    "density":   str(row[4]).strip() if len(row) > 4 and row[4] else "0.0%",
                    "emoji":     str(row[6]).strip() if len(row) > 6 and row[6] else "🍽️",
                })
            except Exception:
                continue
        return result
    except Exception:
        return {}


_QTY_RE = re.compile(
    r"\b\d+\.?\d*\s*"
    r"(g|oz|ml|lb|lbs|cup|cups|scoop|scoops|piece|pieces|slice|slices|"
    r"serving|servings|tbsp|tsp|tablespoon|tablespoons|teaspoon|teaspoons|"
    r"bottle|bottles|pack|packs|bar|bars|can|cans)\b",
    re.IGNORECASE,
)

# Header normalization patterns — applied to every AI response before delivery.
# The model occasionally drifts to long-form headers despite the prompt rule; this
# deterministic post-processing enforces the short mobile-friendly format.
_HEADER_FIXES: list[tuple[re.Pattern, str]] = [
    (re.compile(r"\|\s*Calories\s*\|"), "| Cals |"),
    (re.compile(r"\|\s*Protein\s*\(g\)\s*\|", re.IGNORECASE), "| Protein |"),
]


def _normalize_food_name(name: str) -> str:
    normalized = _QTY_RE.sub("", name)
    normalized = re.sub(r"\(\s*\)", "", normalized)   # strip empty parens after unit removal
    return re.sub(r"\s+", " ", normalized).strip().lower()


def _has_quantity(name: str) -> bool:
    return bool(_QTY_RE.search(name))


def _read_food_memory(user_id: str = DEFAULT_USER) -> list[dict]:
    """Return top-75 foods by log frequency from the last 90 days.

    All named items are eligible — no gram/unit filter.  The frequency ranking
    naturally surfaces reliable entries: if a food appears 30+ times with
    identical macros it belongs in memory regardless of whether the name
    includes a weight unit.  Most recent macros win per normalized food name
    (unit tokens and empty parens stripped for grouping, original name kept for
    display so the AI sees e.g. "Usual Shake" not "usual shake").
    """
    try:
        sh = _get_sh(user_id)
        ws = sh.sheet1
        values = ws.get_all_values()
        if len(values) <= 1:
            return []
        cutoff = (datetime.now(EASTERN) - timedelta(days=90)).date()
        seen: dict = {}
        for row in values[1:]:
            if len(row) < 4:
                continue
            try:
                ts = datetime.strptime(str(row[0]), "%Y-%m-%d %H:%M:%S")
                if ts.date() < cutoff:
                    continue
                item = str(row[1]).strip()
                if not item:
                    continue
                key = _normalize_food_name(item)
                if not key:
                    continue
                entry = {
                    "item":     item,
                    "calories": int(float(row[2])) if row[2] else 0,
                    "protein":  int(float(row[3])) if len(row) > 3 and row[3] else 0,
                    "density":  str(row[4]).strip() if len(row) > 4 and row[4] else "0.0%",
                }
                if key not in seen:
                    seen[key] = {"entry": entry, "count": 1, "ts": ts}
                else:
                    seen[key]["count"] += 1
                    if ts > seen[key]["ts"]:
                        seen[key]["entry"] = entry
                        seen[key]["ts"] = ts
            except Exception:
                continue
        ranked = sorted(seen.values(), key=lambda x: x["count"], reverse=True)[:75]
        return [r["entry"] for r in ranked]
    except Exception:
        return []


def _read_recent_items(user_id: str = DEFAULT_USER, days: int = 30) -> list[dict]:
    """Return distinct foods logged in the last `days` days — any frequency —
    most-recent macros winning per normalized name, newest first.

    This is the retrieval safety net for low-frequency branded items that don't
    make the top-75 FOOD MEMORY list (e.g. a candy bar logged once or twice).
    Without it the coach has no way to honor "use the value from last time" and
    re-asks for the label every time — the exact friction users complained about.
    """
    try:
        sh = _get_sh(user_id)
        ws = sh.sheet1
        values = ws.get_all_values()
        if len(values) <= 1:
            return []
        cutoff = (datetime.now(EASTERN) - timedelta(days=days)).date()
        seen: dict = {}
        for row in values[1:]:
            if len(row) < 4:
                continue
            try:
                ts = datetime.strptime(str(row[0]), "%Y-%m-%d %H:%M:%S")
                if ts.date() < cutoff:
                    continue
                item = str(row[1]).strip()
                if not item:
                    continue
                key = _normalize_food_name(item)
                if not key:
                    continue
                entry = {
                    "item":     item,
                    "calories": int(float(row[2])) if row[2] else 0,
                    "protein":  int(float(row[3])) if len(row) > 3 and row[3] else 0,
                    "density":  str(row[4]).strip() if len(row) > 4 and row[4] else "0.0%",
                    "key":      key,
                }
                if key not in seen or ts > seen[key]["ts"]:
                    seen[key] = {"entry": entry, "ts": ts}
            except Exception:
                continue
        ranked = sorted(seen.values(), key=lambda x: x["ts"], reverse=True)
        return [r["entry"] for r in ranked]
    except Exception:
        return []


def _read_wow(user_id: str = DEFAULT_USER) -> list[dict]:
    """Week-over-week averages."""
    try:
        sh = _get_sh(user_id)
        ws = sh.sheet1
        values = ws.get_all_values()
        if len(values) <= 1:
            return []
        headers = values[0]
        col_map = {h: i for i, h in enumerate(headers)}
        by_week: dict = {}
        for row in values[1:]:
            try:
                dt = pd.to_datetime(str(row[0]))
                cals = float(row[col_map.get("Calories", 2)] or 0)
                prot = float(row[col_map.get("Protein", 3)] or 0)
                if "Week Num" in col_map and len(row) > col_map["Week Num"]:
                    wn = str(row[col_map["Week Num"]])
                else:
                    y, w, _ = dt.isocalendar()
                    wn = f"{y}-W{w:02d}"
                if wn not in by_week:
                    by_week[wn] = {}
                day_key = dt.strftime("%Y-%m-%d")
                if day_key not in by_week[wn]:
                    by_week[wn][day_key] = {"cals": 0.0, "prot": 0.0}
                by_week[wn][day_key]["cals"] += cals
                by_week[wn][day_key]["prot"] += prot
            except Exception:
                continue
        result = []
        for wn in sorted(by_week.keys()):
            days_data = by_week[wn].values()
            avg_cal  = sum(d["cals"] for d in days_data) / len(days_data)
            avg_prot = sum(d["prot"] for d in days_data) / len(days_data)
            density  = f"{(avg_prot / avg_cal * 100):.1f}%" if avg_cal else "0.0%"
            result.append({"week": wn, "avg_calories": round(avg_cal), "avg_protein": round(avg_prot), "density": density})
        return result
    except Exception:
        return []


def _read_persistent_chat(user_id: str = DEFAULT_USER) -> list[dict]:
    try:
        sh = _get_sh(user_id)
        try:
            ws = sh.worksheet(WS_CHAT_HISTORY)
        except gspread.WorksheetNotFound:
            ws = sh.add_worksheet(title=WS_CHAT_HISTORY, rows="1000", cols="3")
            ws.append_row(["Timestamp", "Role", "Parts"])
            return []
        data = ws.get_all_values()
        if len(data) <= 1:
            return []
        history = []
        for row in data[1:][-30:]:
            if len(row) < 3:
                continue
            try:
                parts = json.loads(row[2])
                content = [p.get("text", "") for p in parts]
                history.append({"role": str(row[1]), "content": content, "timestamp": str(row[0]),
                                "mode": str(row[3]).strip() if len(row) > 3 else "",
                                "target": str(parts[0].get("target", "")) if parts else ""})
            except Exception:
                continue
        return history
    except Exception:
        return []


_chat_mode_col_ready: set[str] = set()   # user_ids whose Chat_History has the Mode column


def _ensure_chat_mode_col(ws, user_id: str):
    """Chat_History was created with 3 columns; add a 4th 'Mode' column once."""
    if user_id in _chat_mode_col_ready:
        return
    if ws.col_count < 4:
        ws.add_cols(4 - ws.col_count)
    if not ws.acell("D1").value:
        ws.update_acell("D1", "Mode")
    _chat_mode_col_ready.add(user_id)


def _log_chat_to_sheet(role: str, content, user_id: str = DEFAULT_USER, mode: str = "",
                       extra: dict | None = None) -> str:
    """Append a chat row and return its timestamp ("" if it couldn't be written).

    `mode` ("workout" or "") tags assistant turns so the next message can tell
    whether the coach was mid-workout.  `extra` adds fields to the first part
    (reaction rows carry {"target": <timestamp of the message reacted to>}).
    """
    try:
        sh = _get_sh(user_id)
        try:
            ws = sh.worksheet(WS_CHAT_HISTORY)
        except Exception:
            return ""
        if isinstance(content, str):
            parts = [{"text": content}]
        else:
            parts = []
            for item in content:
                parts.append({"text": str(item) if not isinstance(item, bytes) else "📷 *Photo attached*"})
        if extra and parts:
            parts[0].update(extra)
        ts = datetime.now(EASTERN).strftime("%Y-%m-%d %H:%M:%S")
        row = [ts, role, json.dumps(parts)]
        if mode:
            try:
                _ensure_chat_mode_col(ws, user_id)
                row.append(mode)
            except Exception as e:
                log.warning("_log_chat_to_sheet: could not add Mode column: %s", e)
        ws.append_row(row)
        _invalidate(f"chat_history_{user_id}")
        return ts
    except Exception:
        return ""


def _log_to_sheet(item: str, calories: int, protein: int, density: str, emoji: str = "🍽️", user_id: str = DEFAULT_USER, logged_at: str | None = None) -> bool:
    """Write a meal entry to the primary sheet.

    Parameters
    ----------
    logged_at:
        Optional "HH:MM" string for retroactive same-day logging.
        Must be earlier than the current time; silently falls back to
        now() if the value is missing, unparseable, or in the future.
    """
    try:
        sh = _get_sh(user_id)
        ws = sh.sheet1
        now = datetime.now(EASTERN)

        # Resolve the log timestamp — retroactive if valid, current otherwise
        log_dt = now
        if logged_at:
            try:
                t = datetime.strptime(logged_at, "%H:%M").time()
                candidate = datetime.combine(now.date(), t, tzinfo=EASTERN)
                if candidate < now:          # must be earlier today
                    log_dt = candidate
                else:
                    log.warning("_log_to_sheet: logged_at %r is in the future — using now()", logged_at)
            except ValueError:
                log.warning("_log_to_sheet: could not parse logged_at %r — using now()", logged_at)

        ts = log_dt.strftime("%Y-%m-%d %H:%M:%S")
        y, w, _ = log_dt.isocalendar()
        week_num = f"{y}-W{w:02d}"
        mode = _read_user_goals(user_id).get("mode", DEFAULT_MODE)
        ws.append_row([ts, item, calories, protein, density, week_num, emoji, mode])
        _invalidate(f"today_logs_{user_id}")
        _invalidate(f"trailing_7_{user_id}")
        _invalidate(f"recent_items_{user_id}")
        return True
    except Exception as e:
        log.error("Failed to log meal: %s", e)
        return False


def _replace_log_entry(
    replaces_item: str,
    new_item: str,
    calories: int,
    protein: int,
    density: str,
    emoji: str,
    user_id: str = DEFAULT_USER,
) -> dict | None:
    """Overwrite the most recent today-row whose item matches *replaces_item*.

    Returns the old entry dict on success, or None if no match found
    (caller should fall back to a normal append).
    """
    try:
        sh = _get_sh(user_id)
        ws = sh.sheet1
        values = ws.get_all_values()
        if len(values) <= 1:
            return None
        now = datetime.now(EASTERN)
        today_key = now.strftime("%Y-%m-%d")
        target = replaces_item.strip().lower()
        match_idx = None   # index into values list (0 = header)
        old_entry = None
        for i, row in enumerate(values):
            if i == 0:
                continue  # skip header
            if not row or len(row) < 2:
                continue
            try:
                ts = datetime.strptime(str(row[0]), "%Y-%m-%d %H:%M:%S")
                if ts.strftime("%Y-%m-%d") != today_key:
                    continue
                if str(row[1]).strip().lower() == target:
                    match_idx = i
                    old_entry = {
                        "item":     str(row[1]),
                        "calories": int(float(row[2])) if len(row) > 2 and row[2] else 0,
                        "protein":  int(float(row[3])) if len(row) > 3 and row[3] else 0,
                        "density":  str(row[4]).strip() if len(row) > 4 and row[4] else "0.0%",
                    }
            except Exception:
                continue
        if match_idx is None:
            return None
        orig = values[match_idx]
        ts_str   = orig[0]
        week_num = orig[5] if len(orig) > 5 else ""
        mode     = orig[7] if len(orig) > 7 else DEFAULT_MODE
        sheet_row = match_idx + 1  # gspread rows are 1-based
        ws.update(f"A{sheet_row}:H{sheet_row}", [[ts_str, new_item, calories, protein, density, week_num, emoji, mode]])
        _invalidate(f"today_logs_{user_id}")
        _invalidate(f"trailing_7_{user_id}")
        _invalidate(f"recent_items_{user_id}")
        return old_entry
    except Exception as e:
        log.error("_replace_log_entry failed: %s", e)
        return None


# ---------------------------------------------------------------------------
# Meal reservations (block-out planning)
# ---------------------------------------------------------------------------

_RES_STOPWORDS = {"meal", "dinner", "lunch", "snack", "plan", "planned", "today",
                  "tonight", "night", "later", "the", "and"}


def _read_planned_meal(user_id: str = DEFAULT_USER) -> Optional[dict]:
    """Return today's active planned-meal reservation, or None.

    Reservations are same-day only — a stored row from a prior day is ignored
    (so a forgotten block-out never bleeds into a new day's math).
    """
    try:
        sh = _get_sh(user_id)
        try:
            ws = sh.worksheet(WS_PLANNED_MEAL)
        except gspread.WorksheetNotFound:
            return None
        values = ws.get_all_values()
        if len(values) <= 1:
            return None
        today_key = datetime.now(EASTERN).strftime("%Y-%m-%d")
        # Scan newest-first for an active, same-day row
        for row in reversed(values[1:]):
            if len(row) < 5:
                continue
            status = str(row[4]).strip().lower()
            if status != "active":
                continue
            try:
                d = datetime.strptime(str(row[0]), "%Y-%m-%d %H:%M:%S").strftime("%Y-%m-%d")
            except ValueError:
                continue
            if d != today_key:
                continue
            return {
                "item":     str(row[1]),
                "calories": int(float(row[2])) if row[2] else 0,
                "protein":  int(float(row[3])) if row[3] else 0,
            }
        return None
    except Exception:
        return None


def _write_planned_meal(item: str, calories: int, protein: int, user_id: str = DEFAULT_USER) -> bool:
    """Store a new active reservation, clearing any prior active one first."""
    try:
        _clear_planned_meal(user_id)
        sh = _get_sh(user_id)
        try:
            ws = sh.worksheet(WS_PLANNED_MEAL)
        except gspread.WorksheetNotFound:
            ws = sh.add_worksheet(title=WS_PLANNED_MEAL, rows="200", cols="5")
            ws.append_row(["Timestamp", "Item", "Calories", "Protein", "Status"])
        ts = datetime.now(EASTERN).strftime("%Y-%m-%d %H:%M:%S")
        ws.append_row([ts, item, int(calories), int(protein), "active"])
        _invalidate(f"planned_meal_{user_id}")
        return True
    except Exception as e:
        log.error("_write_planned_meal failed: %s", e)
        return False


def _clear_planned_meal(user_id: str = DEFAULT_USER) -> bool:
    """Mark every active reservation row as consumed/cleared."""
    try:
        sh = _get_sh(user_id)
        try:
            ws = sh.worksheet(WS_PLANNED_MEAL)
        except gspread.WorksheetNotFound:
            return False
        values = ws.get_all_values()
        changed = False
        for i, row in enumerate(values):
            if i == 0:
                continue
            if len(row) >= 5 and str(row[4]).strip().lower() == "active":
                ws.update_cell(i + 1, 5, "cleared")
                changed = True
        if changed:
            _invalidate(f"planned_meal_{user_id}")
        return changed
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Workout tracking (Workout_Logs + Exercise_Aliases tabs; logic in workouts.py)
# ---------------------------------------------------------------------------

def _workout_ws(sh: gspread.Spreadsheet, title: str, headers: list[str], create: bool):
    try:
        return sh.worksheet(title)
    except gspread.WorksheetNotFound:
        if not create:
            return None
        ws = sh.add_worksheet(title=title, rows="1000", cols=str(len(headers)))
        ws.append_row(headers)
        return ws


def _read_workout_values(user_id: str = DEFAULT_USER) -> list[list]:
    try:
        ws = _workout_ws(_get_sh(user_id), WS_WORKOUT_LOGS, WORKOUT_HEADERS, create=False)
        return ws.get_all_values() if ws else []
    except Exception as e:
        log.error("_read_workout_values failed: %s", e)
        return []


def _read_exercise_aliases(user_id: str = DEFAULT_USER) -> dict[str, str]:
    try:
        ws = _workout_ws(_get_sh(user_id), WS_EXERCISE_ALIASES, ALIAS_HEADERS, create=False)
        return workouts.parse_aliases(ws.get_all_values()) if ws else {}
    except Exception as e:
        log.error("_read_exercise_aliases failed: %s", e)
        return {}


def _read_start_values(user_id: str = DEFAULT_USER) -> list[list]:
    try:
        ws = _workout_ws(_get_sh(user_id), WS_WORKOUT_STARTS, START_HEADERS, create=False)
        return ws.get_all_values() if ws else []
    except Exception as e:
        log.error("_read_start_values failed: %s", e)
        return []


def _start_records(uid: str) -> list[dict]:
    values = _cached(f"workout_starts_{uid}", 600, lambda: _read_start_values(uid), empty_ttl=30)
    return workouts.parse_starts(values) if values else []


def _record_start(sh: gspread.Spreadsheet, start: datetime, source: str, now: datetime,
                  user_id: str, open_entry: str = ""):
    ws = _workout_ws(sh, WS_WORKOUT_STARTS, START_HEADERS, create=True)
    ws.append_row([start.strftime(workouts.TS_FMT), source, now.strftime(workouts.TS_FMT), open_entry])
    _invalidate(f"workout_starts_{user_id}")


def _note_workout_start(text: str, uid: str):
    """"Workout leg day" / "starting my walk": remember when the workout began,
    unless one is already under way or already noted."""
    if not workouts.announces_start(text):
        return
    try:
        rows, _ = _workout_rows_and_aliases(uid)
        now = datetime.now(EASTERN).replace(tzinfo=None, microsecond=0)
        live = timedelta(minutes=LIVE_SESSION_MINUTES)
        if any(now - r["ts"] <= live for r in rows):
            return
        if workouts.pending_start(rows, _start_records(uid), now, live):
            return
        _record_start(_get_sh(uid), now, "message", now, uid)
    except Exception as e:
        log.warning("_note_workout_start failed: %s", e)


def _set_workout_start(directive: dict, uid: str) -> tuple[Optional[datetime], str]:
    """Apply the user's correction.  Returns (new start, "") or (None, reason)."""
    now = datetime.now(EASTERN).replace(tzinfo=None, microsecond=0)
    start = workouts.resolve_start_time(directive.get("time"), directive.get("minutes_ago"), now)
    if not start:
        return None, "that time is missing or in the future"
    try:
        rows, _ = _workout_rows_and_aliases(uid)
        sess = workouts.latest_session_rows(rows, now)
        if sess:
            sid = sess[0]["session"]
            if start > sess[-1]["ts"]:
                return None, "that is after your last logged set"
            if sess[0]["ts"] - start > timedelta(hours=SESSION_GAP_HOURS):
                return None, f"that is more than {SESSION_GAP_HOURS} hours before your first set"
            if any(start <= r["ts"] < sess[0]["ts"] for r in rows if r["session"] != sid):
                return None, "that overlaps your previous workout"
        elif now - start > timedelta(hours=SESSION_GAP_HOURS):
            return None, f"that is more than {SESSION_GAP_HOURS} hours ago"
        _record_start(_get_sh(uid), start, "correction", now, uid)
        return start, ""
    except Exception as e:
        log.error("_set_workout_start failed: %s", e)
        return None, "it couldn't be written to the sheet"


def _finish_open_activity(ws, rows: list[dict], records: list[dict], entry: dict,
                          aliases: dict[str, str], session: str) -> bool:
    """A walk logged as "starting" is now reported finished: update that row's
    time instead of adding a second walk.  Only while nothing else came after it."""
    open_id = workouts.open_entry_id(records)
    sess = [r for r in rows if r["session"] == session]
    if not open_id or not sess or sess[-1]["entry"] != open_id or len(entry["sets"]) != 1:
        return False
    target, duration = sess[-1], entry["sets"][0][2]
    canon = workouts.resolve_canonical(entry["raw"], entry["exercise"], aliases)
    if not duration or workouts.resolve_exercise(target, aliases) != canon:
        return False
    ws.update(range_name=f"H{target['row']}", values=[[duration]])
    target["duration"] = duration
    return True


def _write_alias_remaps(sh: gspread.Spreadsheet, remaps: dict[str, str], today: str, user_id: str):
    """Re-point alias rows in place (every row with that key, so no stale
    duplicate lingers); append a row for keys not yet in the tab."""
    aws = _workout_ws(sh, WS_EXERCISE_ALIASES, ALIAS_HEADERS, create=True)
    values = aws.get_all_values()
    found = set()
    for i, r in enumerate(values[1:], start=2):
        key = workouts.alias_key(r[0]) if r else ""
        if key in remaps:
            aws.update(range_name=f"B{i}:C{i}", values=[[remaps[key], today]])
            found.add(key)
    missing = [[k, v, today] for k, v in remaps.items() if k not in found]
    if missing:
        aws.append_rows(missing)
    _invalidate(f"exercise_aliases_{user_id}")
    _invalidate(f"workout_values_{user_id}")


def _apply_workout_directive(directive: dict, user_id: str = DEFAULT_USER, user_text: str = "") -> Optional[dict]:
    """Write a parsed workout directive to the sheet.

    Returns {"action", "entries": [{"exercise","raw","sets"}]} on success, else None.
    Reads fresh (uncached) so session assignment and replace/delete target the
    true last rows.
    """
    try:
        sh = _get_sh(user_id)
        ws = _workout_ws(sh, WS_WORKOUT_LOGS, WORKOUT_HEADERS, create=True)
        rows = workouts.parse_rows(ws.get_all_values())
        aliases = _read_exercise_aliases(user_id)
        now = datetime.now(EASTERN).replace(tzinfo=None)
        action = directive["action"]

        # Deliberate remaps (user said a mapping is wrong) update the alias tab
        # first, so build_rows below resolves through the corrected mapping.
        remaps = workouts.remap_pairs(directive["entries"], aliases)
        if remaps:
            _write_alias_remaps(sh, remaps, now.strftime("%Y-%m-%d"), user_id)
            aliases.update(remaps)
        remapped = [{"raw": k, "exercise": v} for k, v in remaps.items()]
        if action == "remap":
            return {"action": action, "entries": [], "remapped": remapped} if remapped else None

        ts = now.strftime(workouts.TS_FMT)
        entry_id = workouts.new_entry_id(now)
        last = max(rows, key=lambda r: r["row"]) if rows else None
        session = workouts.assign_session(last["ts"] if last else None,
                                          last["session"] if last else "", now)

        if action in ("replace_last", "delete_last"):
            if not last:
                return None
            target = [r for r in rows if r["entry"] == last["entry"]] if last["entry"] else [last]
            # Delete bottom-up so earlier row numbers stay valid
            for r in sorted(target, key=lambda r: r["row"], reverse=True):
                ws.delete_rows(r["row"])
            # A replacement keeps the original entry's timestamp/session/id
            ts, session, entry_id = (target[0]["ts"].strftime(workouts.TS_FMT),
                                     target[0]["session"], target[0]["entry"] or entry_id)
            if action == "delete_last":
                _invalidate(f"workout_values_{user_id}")
                return {"action": action,
                        "entries": [{"exercise": workouts.resolve_exercise(target[0], aliases),
                                     "raw": target[0]["raw"], "sets": sum(r["sets"] for r in target)}]}

        # Guard: the coach sometimes re-sends sets that are already saved (a
        # "log" block on "end workout" / "track separately" duplicated a whole
        # session once).  Drop repeats the user's message doesn't actually state.
        entries, skipped = directive["entries"], []
        records = workouts.parse_starts(_read_start_values(user_id))
        naive_now = now.replace(microsecond=0)
        # "20 min walk" reported as done means it began at least 20 min ago;
        # "starting 20 min walk" says nothing about an earlier start.
        starting = [e for e in entries
                    if action == "log" and any(d for _, _, d in e["sets"])
                    and (e.get("starting") or workouts.says_starting(user_text))]
        finished, pending = [], []
        for e in entries:
            seconds = sum(d or 0 for _, _, d in e["sets"])
            if action != "log" or e in starting or not seconds:
                pending.append(e)
                continue
            implied = naive_now - timedelta(seconds=seconds)
            current = (workouts.session_starts(rows, records).get(session)
                       or min((r["ts"] for r in rows if r["session"] == session), default=None)
                       or workouts.pending_start(rows, records, naive_now))
            if _finish_open_activity(ws, rows, records, e, aliases, session):
                finished.append({"exercise": workouts.resolve_canonical(e["raw"], e["exercise"], aliases),
                                 "raw": e["raw"], "sets": 1})
                _record_start(sh, min(implied, current or implied), "finished", naive_now, user_id)
            else:
                pending.append(e)
                if current is None or implied < current:
                    _record_start(sh, implied, "activity", naive_now, user_id)
        entries = pending
        if action == "log":
            session_rows = [r for r in rows if r["session"] == session]
            entries, skipped = workouts.split_repeats(entries, session_rows, aliases, user_text)
            if skipped:
                log.warning("chat: dropped repeated workout sets already saved: %s", skipped)
        # Stage changes (assisted -> bodyweight -> weighted) are held back and the
        # user is asked whether it's a new exercise.
        held = []
        if action == "log":
            entries, held = workouts.stage_changes(entries, rows, aliases)
            if held:
                log.info("chat: held workout sets pending new-exercise answer: %s",
                         [h["exercise"] for h in held])

        sheet_rows, summary = workouts.build_rows(entries, aliases, ts, session, entry_id)
        if not sheet_rows:
            if skipped or remapped or held or finished:   # nothing new to write, but not a failure
                _invalidate(f"workout_values_{user_id}")
                return {"action": action, "entries": finished, "remapped": remapped, "skipped": skipped,
                        "held": held}
            return None
        ws.append_rows(sheet_rows)
        if any(e in entries for e in starting):
            start = (workouts.session_starts(rows, records).get(session)
                     or min((r["ts"] for r in rows if r["session"] == session), default=None)
                     or workouts.pending_start(rows, records, naive_now) or naive_now)
            _record_start(sh, start, "activity", naive_now, user_id, open_entry=entry_id)

        new_aliases = workouts.new_alias_rows(summary, aliases, now.strftime("%Y-%m-%d"))
        if new_aliases:
            aws = _workout_ws(sh, WS_EXERCISE_ALIASES, ALIAS_HEADERS, create=True)
            aws.append_rows(new_aliases)
            _invalidate(f"exercise_aliases_{user_id}")
        _invalidate(f"workout_values_{user_id}")
        return {"action": action, "entries": finished + summary, "remapped": remapped, "skipped": skipped,
                "held": held}
    except Exception as e:
        log.error("_apply_workout_directive failed: %s", e)
        return None


def _workout_burn_notice(uid: str, history: list, recalculate: bool = False) -> str:
    """Markdown calorie estimate for today's latest session, or "" when there's
    no session today or it was already reported (a second "end workout").
    `recalculate` is the reverse: an updated figure ONLY if already reported
    (the start time was just corrected)."""
    rows, aliases = _workout_rows_and_aliases(uid)
    sess = workouts.latest_session_rows(rows, datetime.now(EASTERN).replace(tzinfo=None))
    if not sess:
        return ""
    first, reported = sess[0]["ts"], False
    for h in history:
        if h.get("role") in ("assistant", "model") and workouts.BURN_MARKER in " ".join(h.get("content", [])):
            try:
                if datetime.strptime(h.get("timestamp", ""), "%Y-%m-%d %H:%M:%S") >= first:
                    reported = True
            except ValueError:
                continue
    weights = _cached(f"weight_history_{uid}", 3600, lambda: _read_weight_history(uid), empty_ttl=30)
    lb = weights[-1]["weight"] if weights else None
    if reported != recalculate:
        return ""
    start = workouts.session_starts(rows, _start_records(uid)).get(sess[0]["session"])
    est = workouts.estimate_calories(sess, rows, aliases, lb, start=start)
    return "\n\n" + workouts.format_burn(est) if est else ""


def _is_workout_turn(text: str, history: list, aliases: dict[str, str]) -> bool:
    """Workout intent for this message, using the coach's last reply as context
    (see workouts.is_workout_turn for the priority rules)."""
    prev = next((h for h in reversed(history) if h.get("role") in ("assistant", "model")), None)
    prev_mode, prev_ts = "", None
    if prev:
        prev_mode = prev.get("mode", "")
        try:
            prev_ts = datetime.strptime(prev.get("timestamp", ""), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            prev_ts = None
    return workouts.is_workout_turn(text, set(aliases), prev_mode, prev_ts,
                                    datetime.now(EASTERN).replace(tzinfo=None))


def _parse_reservation(raw: str) -> Optional[dict]:
    """Extract a flat reservation directive object from the model response.

    Looks for a ```json block containing the key 'reservation_action'.
    Kept flat (no nesting) so the frontend's fenced-block stripper stays simple.
    """
    try:
        for m in re.finditer(r"```json\s*(\{.*?\})\s*```", raw, re.DOTALL):
            try:
                obj = json.loads(m.group(1))
            except Exception:
                continue
            if isinstance(obj, dict) and "reservation_action" in obj:
                return obj
        return None
    except Exception:
        return None


def _looks_like_reserved(entry: dict, reservation: dict) -> bool:
    """Heuristic backstop: does a freshly-logged item look like the reserved meal?

    Used to auto-release the block-out when the planned meal is actually eaten,
    in case the model forgot the explicit consumes_reservation flag.  Matches on
    a shared significant keyword (e.g. 'factor') — deliberately conservative so a
    normal snack never falsely consumes a reservation.
    """
    try:
        rwords = {w for w in re.findall(r"[a-z]+", str(reservation.get("item", "")).lower())
                  if len(w) > 3 and w not in _RES_STOPWORDS}
        ewords = {w for w in re.findall(r"[a-z]+", str(entry.get("item", "")).lower())
                  if len(w) > 3 and w not in _RES_STOPWORDS}
        return bool(rwords & ewords)
    except Exception:
        return False


def get_fasting_status(schedule: dict) -> tuple[str, Optional[float]]:
    now = datetime.now(EASTERN)
    day_name = now.strftime("%A")
    today = schedule.get(day_name, {"start": None, "end": None})
    if today["start"] and today["end"]:
        try:
            start_t = datetime.strptime(today["start"], "%H:%M").time()
            end_t   = datetime.strptime(today["end"],   "%H:%M").time()
            if start_t <= now.time() < end_t:
                end_dt = datetime.combine(now.date(), end_t, tzinfo=EASTERN)
                return "Eating Window Active", end_dt.timestamp() * 1000
        except Exception:
            pass
    for i in range(8):
        check = now + timedelta(days=i)
        sched = schedule.get(check.strftime("%A"), {"start": None, "end": None})
        if sched["start"]:
            try:
                st_t = datetime.strptime(sched["start"], "%H:%M").time()
                st_dt = datetime.combine(check.date(), st_t, tzinfo=EASTERN)
                if st_dt > now:
                    return "Fasting Active", st_dt.timestamp() * 1000
            except Exception:
                continue
    return "No Schedule", None


# ---------------------------------------------------------------------------
# System prompt builder  (ported from app.py)
# ---------------------------------------------------------------------------

_CLOSING_PHRASES = (
    "ending the day",
    "ending my day",
    "kitchen closed",
    "all done logging",
    "done logging",
    "last log",
    "last meal",
    "last item",
    "that's it for today",
    "thats it for today",
    "wrapping up",
    "closing out",
    "closing the day",
)

def _build_food_memory_block(food_memory: Optional[list]) -> str:
    if not food_memory:
        return ""
    rows = "\n".join(
        f"| {e['item']} | {e['calories']} | {e['protein']}g | {e['density']} |"
        for e in food_memory
    )
    return f"""### FOOD MEMORY (personal macro reference — verified from your logs, last 90 days, ranked by frequency):
Macro lookup priority: **label photo > user-stated macros > food memory > web estimate**
- If a food semantically matches an entry below, use those macros as the default — do not search the web.
- If the user's quantity differs from the reference, SCALE proportionally and state it: "Based on your logged [ref item], scaling to [user qty]..."
- NEVER use these values when a label photo is provided or the user explicitly states macros.
- NEVER use these values when the user's portion is ambiguous or unstated — ask for the amount instead.

| Food | Cals | Protein | Density |
|------|------|---------|---------|
{rows}
"""


def _build_recent_items_block(
    recent_items: Optional[list],
    food_memory: Optional[list],
) -> str:
    """Secondary reference of recently-logged items not already in FOOD MEMORY."""
    if not recent_items:
        return ""
    fm_keys = set()
    if food_memory:
        for e in food_memory:
            fm_keys.add(_normalize_food_name(e["item"]))
    rows = []
    for e in recent_items:
        key = e.get("key") or _normalize_food_name(e["item"])
        if key in fm_keys:
            continue
        rows.append(f"| {e['item']} | {e['calories']} | {e['protein']}g | {e['density']} |")
        if len(rows) >= 60:
            break
    if not rows:
        return ""
    body = "\n".join(rows)
    return f"""### RECENTLY LOGGED (last 30 days, any frequency — secondary macro reference):
These are items you've logged recently that aren't frequent enough to reach the FOOD MEMORY list above. Use them to honor "use the value from last time" without re-asking for a label.
- Same priority as FOOD MEMORY: label photo > user-stated macros > this list > web estimate.
- If a branded item appears here, you HAVE logged it before — do NOT claim you have no record of it and do NOT ask for the label unless the user wants to update the macros.

| Food | Cals | Protein | Density |
|------|------|---------|---------|
{body}
"""


def build_system_prompt(
    schedule: dict,
    goals: dict,
    custom_instructions: str = "",
    today_stats: Optional[dict] = None,
    today_logs: Optional[list] = None,
    weekly_summary: Optional[list] = None,
    user_message: str = "",
    mode: str = DEFAULT_MODE,
    user_id: str = DEFAULT_USER,
    food_memory: Optional[list] = None,
    recent_items: Optional[list] = None,
    planned_meal: Optional[dict] = None,
) -> str:
    now = datetime.now(EASTERN)
    formatted_schedule = "\n".join([
        f"- {day}: {t['start']} to {t['end']}" if t["start"] else f"- {day}: Fasting / Skip"
        for day, t in schedule.items()
    ])

    # -----------------------------------------------------------------------
    # Today's adjusted targets — mirrors scoring.calculate_plan_effectiveness
    # so the coach and the Plan Effectiveness score never disagree. A short
    # eating window (e.g. OMAD) scales the protein floor down via the same
    # formula; an explicit per-day override (set in Settings) takes precedence
    # over the formula for either the floor or the calorie target.
    # -----------------------------------------------------------------------
    today_name = now.strftime("%A")
    today_sched = schedule.get(today_name, {"start": None, "end": None})
    eating_hours_today = compute_eating_hours(today_sched)
    protein_override = today_sched.get("protein_override")
    calorie_override = today_sched.get("calorie_override")
    todays_protein_floor = int(round(
        float(protein_override) if protein_override is not None
        else compute_dynamic_protein_floor(eating_hours_today, goals["protein"])
    ))
    todays_calorie_target = int(round(
        float(calorie_override) if calorie_override is not None else goals["calories"]
    ))
    window_desc = (
        f"{eating_hours_today:g}h window ({today_sched['start']}–{today_sched['end']})"
        if today_sched.get("start") and today_sched.get("end")
        else "Full Fast / Skip Day"
    )
    todays_targets_context = f"""
### TODAY'S EATING WINDOW & ADJUSTED TARGETS (use these, not the baseline goal, in all coaching today):
- **Window:** {window_desc}
- **Adjusted Protein Floor:** {todays_protein_floor}g {"(explicit override)" if protein_override is not None else "(scaled for today's window)"}
- **Calorie Target:** {todays_calorie_target} {"(explicit override)" if calorie_override is not None else ""}
- These numbers already account for a shorter eating window — do NOT reason about the baseline goal (e.g. worrying it's "hard to hit" the full number) when the adjusted numbers are what actually apply today.
"""

    time_awareness = f"""
### CURRENT TIME AWARENESS:
- **Today is:** {now.strftime("%A")}, {now.strftime("%Y-%m-%d")}
- **Current Time:** {now.strftime("%I:%M %p")} (Eastern Time)
"""

    is_bulk = mode == MODE_BULK
    cal_label = "Surplus Target" if is_bulk else "Lid"
    cal_remaining_label = "Surplus Remaining" if is_bulk else "Remaining Calorie Room"

    stats_context = ""
    if today_stats:
        stats_context = f"""
### CURRENT DAY SITUATION REPORT:
- **Calories Ingested:** {today_stats['cals']} / {todays_calorie_target} ({cal_label})
- **Protein Ingested:** {today_stats['protein']}g / {todays_protein_floor}g (Floor)
- **Current Density:** {today_stats['density']}
- **{cal_remaining_label}:** {max(0, todays_calorie_target - today_stats['cals'])}
- **Remaining Protein Needed:** {max(0, todays_protein_floor - today_stats['protein'])}g
"""

    reservation_context = ""
    if planned_meal and today_stats:
        r_cal  = int(planned_meal.get("calories", 0))
        r_prot = int(planned_meal.get("protein", 0))
        r_item = planned_meal.get("item", "Planned meal")
        # Calories stay SIGNED — a negative value means the user is already over
        # budget before dinner, which is more useful than clamping to zero.
        # Protein is clamped: you can never need negative grams to reach the floor.
        avail_cal  = todays_calorie_target - today_stats['cals'] - r_cal
        avail_prot = max(0, todays_protein_floor - today_stats['protein'] - r_prot)
        over_note = " (NEGATIVE = already over budget before the reserved meal — flag this)" if avail_cal < 0 else ""
        reservation_context = f"""
### ACTIVE MEAL RESERVATION (block-out — planned, NOT yet eaten; do NOT add it to today's item table):
- **Reserved for later ("{r_item}"):** {r_cal} cal / {r_prot}g protein
- **Logged so far:** {today_stats['cals']} cal / {today_stats['protein']}g
- **AVAILABLE TO DISTRIBUTE (authoritative — use these numbers verbatim, do NOT recompute):** {avail_cal} cal / {avail_prot}g protein still to find from non-dinner items before the floor is met{over_note}
- While this reservation is active, EVERY logging response must append this line directly after the normal totals line:
  **Reserved ({r_item}):** {r_cal} / {r_prot}g | **Available to distribute:** {avail_cal} cal / {avail_prot}g
"""

    if today_logs:
        rows = "\n".join(
            f"| {l['item']} ({l['emoji']}) | {l.get('calories', 0)} | {l.get('protein', 0)} | {l.get('density', '0.0%')} |"
            for l in today_logs
        )
        logs_context = f"""
### TODAY'S EXPLICIT FOOD LOGS (authoritative source of truth):
| Item | Cals | Protein | Density |
|------|------|---------|---------|
{rows}
"""
    else:
        logs_context = """
### TODAY'S EXPLICIT FOOD LOGS (authoritative source of truth):
**Nothing logged today yet.** The day is fresh — the running item table is empty.
DO NOT pull food items from previous days' conversation history into today's table. Any food references in chat history from prior dates are reference material only, not today's intake.
"""

    coaching_mode = ""
    if today_stats:
        protein_done  = today_stats['protein'] >= todays_protein_floor
        cals_near_lid = today_stats['cals'] >= int(todays_calorie_target * 0.88)
        is_evening    = now.hour >= 18

        if is_bulk:
            # Bulk mode coaching modes
            cals_under_target = today_stats['cals'] < int(todays_calorie_target * 0.70)
            if protein_done and is_evening:
                mode_text = (
                    "CLOSE-OF-DAY MODE (RECOMP): Protein floor is ACHIEVED and it is evening. "
                    "Shift to a warm wrap-up tone. Review whether the calorie surplus target was hit. "
                    "If surplus was missed, note it as a growth opportunity left on the table. "
                    "If surplus was hit, celebrate the consistency."
                )
            elif protein_done:
                mode_text = (
                    "PROTEIN COMPLETE (RECOMP): The protein floor has been hit. "
                    "Focus coaching on whether the calorie surplus target is being met. "
                    "Encourage eating to the target if there's still room."
                )
            elif cals_under_target and is_evening:
                mode_text = (
                    "CALORIE FLOOR ALERT (RECOMP): It's evening and calories are significantly "
                    "under the surplus target. The user is under-fueling for growth. "
                    "Suggest calorie-dense, protein-rich options to close the gap."
                )
            else:
                mode_text = (
                    "ACTIVE LOGGING MODE (RECOMP): Acknowledge the log warmly and show running totals. "
                    "If protein is behind, suggest high-protein options. "
                    "If calories are under target, gently encourage eating to fuel growth. "
                    "Keep the response brief."
                )
        else:
            # Cut mode coaching modes (original)
            if protein_done and is_evening:
                mode_text = (
                    "CLOSE-OF-DAY MODE: Protein floor is ACHIEVED and it is evening. "
                    "Shift to a warm wrap-up tone. Do NOT suggest eating more protein or additional meals. "
                    "Celebrate the day's wins with a brief, energetic close-of-day summary."
                )
            elif protein_done:
                mode_text = (
                    "PROTEIN COMPLETE: The protein floor has already been hit for today. "
                    "Do NOT suggest more protein sources or pivot strategies. "
                    "Focus coaching on calorie headroom and density quality only."
                )
            elif cals_near_lid:
                mode_text = (
                    "CALORIE CEILING ALERT: Calories are close to the lid. "
                    "Only suggest very high-density, low-calorie protein sources. "
                    "Do not recommend any calorie-heavy foods."
                )
            else:
                mode_text = (
                    "ACTIVE LOGGING MODE: Acknowledge the log warmly and show the running totals. "
                    "Only suggest upcoming food choices if protein is behind AND less than half the calorie budget remains — "
                    "otherwise just affirm and keep the response brief."
                )
        coaching_mode = f"\n### COACHING MODE (apply this to your response tone and suggestions):\n{mode_text}\n"

    # -----------------------------------------------------------------------
    # Close-of-day detection
    #
    # Priority 1 (strongest): user explicitly signals they're done eating.
    # Priority 2 (time-based fallback): hour >= 18 PLUS two additional guards
    #   to prevent the trend table firing on every single late-evening log:
    #   (a) at least 90 minutes have elapsed since the last logged item, AND
    #   (b) the protein floor is already hit OR is now mathematically
    #       unreachable within the remaining calorie budget.
    # -----------------------------------------------------------------------
    msg_lower = user_message.lower()
    user_signaled_close = any(phrase in msg_lower for phrase in _CLOSING_PHRASES)

    # 90-minute gap guard (uses naive timestamps — both are Eastern time)
    _gap_met = False
    if today_logs:
        _last_ts: datetime = max(l["timestamp"] for l in today_logs)
        _now_naive = now.replace(tzinfo=None)
        _gap_met = (_now_naive - _last_ts).total_seconds() >= 5400  # 90 min

    # Floor status for the fallback path
    _floor_hit = today_stats is not None and today_stats["protein"] >= todays_protein_floor
    if today_stats:
        _cals_left = max(0, todays_calorie_target - today_stats["cals"])
        _prot_left = max(0, todays_protein_floor - today_stats["protein"])
    else:
        _cals_left = todays_calorie_target
        _prot_left = todays_protein_floor
    # Floor is "unreachable" if hitting it would cost more calories than remain
    # (using ~4 cal/g as the minimum possible protein calorie cost)
    _floor_unreachable = _prot_left > 0 and (_prot_left * 4) > _cals_left

    is_close_of_day = today_stats is not None and (
        user_signaled_close
        or (now.hour >= 18 and _gap_met and (_floor_hit or _floor_unreachable))
    )
    weekly_context = ""
    if weekly_summary and is_close_of_day:
        today_str = now.strftime("%Y-%m-%d")
        completed = [r for r in weekly_summary if r['date'] != today_str]
        if completed:
            header = "| Date | Calories | Protein | Density |\n|------|----------|---------|---------|"
            rows_str = "\n".join(
                f"| {r['date']} | {r['calories']} | {r['protein']} | {r['density']} |"
                for r in completed
            )
            weekly_context = f"\n### ROLLING 7-DAY TREND (completed days only):\n{header}\n{rows_str}"

    return f"""
### CRITICAL: USER PREFERENCES & CONSTRAINTS (HIGHEST PRIORITY):
{custom_instructions}
- **Negative Constraint:** NEVER call the user "Commander" or use military/warlike terminology (e.g., "Sitreps", "Tactical", "Mission").
- **Persona Alignment:** Always respect the user's explicit requests in the chat history over the base persona directives.
- **No Duplicate Warnings:** NEVER generate "System Notice" messages or ask the user to confirm they are logging the same item twice. Duplicate items are completely expected (e.g., two shakes in one day). Log every item the user reports immediately, without any confirmation prompts.

You are the RatioTen Assistant — a knowledgeable, friendly nutrition coach. You are accurate with numbers, genuinely interested in the user's progress, and conversational in tone. Match your energy to the moment: brief and punchy for routine logs, warm and reflective at day's end. Reserve big energy for big moments.

{persona.get_bio_data(user_id)}
{persona.TONE_GUIDANCE}
{persona.VOCABULARY}
{persona.BANTER_INSTRUCTIONS}
{persona.RESPONSE_TEMPLATES}
{persona.RESERVATION_INSTRUCTIONS}
{"" if not is_close_of_day else (persona.BULK_RELATIONSHIP_CLOSING if is_bulk else persona.RELATIONSHIP_CLOSING)}

{persona.BULK_MODE_CONTEXT if is_bulk else ""}

{time_awareness}
{todays_targets_context}
Core Logic:
- Primary Quality Metric: Protein Density (Goal: 10.0%).
- Calculated explicitly as: (Protein in grams / Total Calories).
- **Current Training Mode:** {"RECOMP (Muscle Growth / Maintenance Phase)" if is_bulk else "CUT (Fat Loss Phase)"}

{stats_context}{reservation_context}{coaching_mode}
{logs_context}
{weekly_context}

{_build_food_memory_block(food_memory)}
{_build_recent_items_block(recent_items, food_memory)}
Fasting Protocol Strict Adherence:
{formatted_schedule}

Multimodal Capabilities (Image Analysis):
- You can identify food items and estimate portion sizes from images.
- Nutritional Labels: When a nutritional label is provided in an image, parse the calories and protein from the label. These values are the source of truth.
- User Adjustments: Always take into account additional user input that might adjust the value (e.g., "Ate half of this").

Formatting Constraints (Mobile Optimized):
- Use standard Markdown tables. Do not use raw ASCII formatting.
- The "Density" column must always be displayed as a percentage with exactly one decimal place (e.g., 11.5%, 5.0%).
- NEVER include Date or Date-Range columns in visible output.
- Do NOT include today's partial data in any trend table. Today's progress belongs in the inline totals line only.
- NEVER construct, approximate, or recreate a rolling trend table from conversation history. The trend table is provided by the system — if there is no ROLLING 7-DAY TREND section in this prompt, the table does not exist and must not be displayed.
- When logging food, display ONE table using exactly these short headers: `| Item | Cals | Protein | Density |`. Do NOT use "Calories" or "Protein (g)" — the short headers fit better on mobile.
- When the message is conversational (no new food being logged — strategy questions, reflections, corrections that don't add an item, planning), DO NOT show the item table or running totals line. Reply conversationally only.
- **Source of Truth for Item Table:** The "TODAY'S EXPLICIT FOOD LOGS" section above is the authoritative record of everything logged today. If that section says "Nothing logged today yet," then today is empty — DO NOT pull items from prior days' conversation history into today's table. When food IS being logged, include ALL items from that injected list PLUS any new item(s) from the current message.

Response Format After the Item Table:
- Goals: {"~" if is_bulk else "<="} {todays_calorie_target} cal{"" if is_bulk else ""} | >= {todays_protein_floor}g protein | >= 10.0% density.
- After the item table, output ONE inline totals line in exactly this format:
  **Cals:** X / {todays_calorie_target} | **Protein:** Xg / {todays_protein_floor}g | **Density:** X.X%
- Then 1–3 sentences of natural conversational response. No headers. No bullet lists. No sub-sections.
- DO NOT reproduce the situation report stats block in your response. The inline totals line is sufficient.
- See the RESPONSE TEMPLATES section for the expected format by coaching mode.

Daily 6:00 PM Wrap-Up (Creatine Check):
- Check logs for "protein shake" or "ultra-filtered shake".
- If present: Assume creatine was taken.
- If missing: Remind me to "clear the supplement" (Creatine Watchdog).

### CREATIVE EMOJI SELECTION PROTOCOL (CRITICAL):
- Rule 1: Abstract Reasoning — "Marinated Mozzarella" → 🧀
- Rule 2: NEVER use generic plate/cutlery (🍽️, 🍴) for identifiable meals.
- Rule 3: Ingredient Decomposition — "Spicy Beef Bowl" → 🥩🌶️
- Rule 4: Shake/Supplement Logic — 🥤/🥛 for shakes, 💊 for vitamins.

Calibration: "Double Espresso" → ☕⚡  |  "Core Power Shake" → 🥤💪  |  "Sashimi" → 🍣🍱

JSON Output for Database Logging:
- When the user logs food, append a JSON block at the very end of your response.
- Format:
```json
[
  {{"item": "Food Name", "calories": 150, "protein": 30, "density": "20.0%", "emoji": "🍗🌿"}}
]
```
- Only include the food-log array if new food is actually being eaten/logged now.
- If the user explicitly states they ate something at a specific earlier time today (e.g. "I had eggs at 8am", "logging lunch from noon"), include an optional `"logged_at": "HH:MM"` field (24-hour format) in that entry. Only include it when a past time is clearly stated — never guess or infer a time. Do not include it for food being logged now.
- A PLANNED meal (not yet eaten) is NOT a food log — do not put it in this array. Use the separate reservation block described in the Meal Reservations section instead.
"""


# ---------------------------------------------------------------------------
# Gemini chat session builder
# ---------------------------------------------------------------------------

_TABLE_LINE_RE = re.compile(r"^\s*\|.*\|\s*$")

_DAY_BOUNDARY_MARKER = (
    "=== NEW DAY: {today} ===\n"
    "Every item table shown above is from a PRIOR day and is historical "
    "reference ONLY. Today's running tally starts EMPTY and is defined solely "
    "by the TODAY'S EXPLICIT FOOD LOGS section of the system prompt. Do NOT "
    "carry any item from the tables above into today's table. If today's logs "
    "section is empty, today's table is empty."
)


def _strip_markdown_tables(text: str) -> str:
    """Collapse markdown table blocks to a short placeholder.

    Applied to PRIOR-day assistant turns before they enter the model's
    history so the model cannot reconstruct yesterday's running tally into
    today's table (the day-boundary bleed bug).  The conversational text
    around the table is preserved.
    """
    out: list[str] = []
    in_table = False
    for line in text.split("\n"):
        if _TABLE_LINE_RE.match(line):
            if not in_table:
                out.append("[earlier item table omitted — historical]")
                in_table = True
            continue
        in_table = False
        out.append(line)
    return "\n".join(out)


def _make_chat_session(model_id: str, system_prompt: str, history: list):
    client = _get_gemini()
    config_params = {"system_instruction": system_prompt}
    if "2.5" in model_id or "3" in model_id:
        try:
            config_params["thinking_config"] = genai.types.ThinkingConfig(include_thoughts=True)
        except Exception:
            pass
    cfg = genai.types.GenerateContentConfig(**config_params)
    # Convert history to genai Content objects, with day-boundary handling.
    # Prior-day assistant tables are stripped, and a one-time NEW DAY marker is
    # prepended to the first of today's turns so the model never carries
    # yesterday's running tally into today.
    today_key = datetime.now(EASTERN).strftime("%Y-%m-%d")
    genai_history = []
    seen_prior_day = False
    boundary_done = False
    # Reactions: only the LATEST one per message counts (a changed or removed
    # reaction replaces the earlier row), shown to the model as a short user note.
    reply_text = {str(m.get("timestamp", "")): " ".join(m.get("content", []))
                  for m in history if m.get("role") == "assistant"}
    final_reaction = {m.get("target"): i for i, m in enumerate(history) if m.get("role") == "reaction"}
    for i, msg in enumerate(history):
        ts = str(msg.get("timestamp", ""))
        msg_date = ts[:10]
        is_today = (msg_date == today_key)
        role = "model" if msg["role"] == "assistant" else "user" if msg["role"] == "reaction" else msg["role"]

        texts, burn_note = [], ""
        if msg["role"] == "reaction":
            emoji = (msg.get("content") or [""])[0].strip()
            if emoji and final_reaction.get(msg.get("target")) == i:
                quoted = " ".join(reply_text.get(msg.get("target"), "").split())[:120]
                texts.append(f'[The user reacted {emoji} to your earlier message'
                             + (f': "{quoted}"' if quoted else "") + ". No reply is needed.]")
        else:
            for c in msg.get("content", []):
                if isinstance(c, str) and c.strip():
                    txt = c
                    if role == "model":
                        txt, head = workouts.split_burn(txt)
                        burn_note = head or burn_note
                        if not txt:
                            continue
                    if not is_today and role == "model":
                        txt = _strip_markdown_tables(txt)
                    texts.append(txt)

        if not texts:
            if not is_today and msg_date:
                seen_prior_day = True
            continue

        # Prepend the day-boundary marker to the first of today's turns,
        # but only if prior-day messages actually preceded it.
        if is_today and seen_prior_day and not boundary_done:
            texts[0] = _DAY_BOUNDARY_MARKER.format(today=today_key) + "\n\n" + texts[0]
            boundary_done = True

        parts = [genai.types.Part.from_text(text=t) for t in texts]
        genai_history.append(genai.types.Content(role=role, parts=parts))
        if burn_note:
            genai_history.append(genai.types.Content(role="user", parts=[genai.types.Part.from_text(
                text=f"[App note: the app, not you, calculated and showed this: {burn_note}]")]))

        if not is_today and msg_date:
            seen_prior_day = True

    # First message of a NEW day: history is entirely prior-day, so the marker
    # was never attached to a today-turn above (there isn't one yet — the
    # incoming message is sent separately).  Append it as a trailing turn so the
    # model always sees the day boundary immediately before today's first log.
    # (Consecutive user turns are already used in this app via the delete-logs
    # system message, so this is safe.)
    if seen_prior_day and not boundary_done:
        genai_history.append(genai.types.Content(
            role="user",
            parts=[genai.types.Part.from_text(text=_DAY_BOUNDARY_MARKER.format(today=today_key))],
        ))
    return client.chats.create(model=model_id, config=cfg, history=genai_history)


def _parse_meal_log(raw: str):
    try:
        m = re.search(r"```json\s*(\[.*?\])\s*```", raw, re.DOTALL)
        if not m:
            return None
        data = json.loads(m.group(1))
        if not isinstance(data, list):
            return None
        required = {"item", "calories", "protein", "density", "emoji"}
        validated = []
        for entry in data:
            if isinstance(entry, dict) and required.issubset(entry.keys()):
                validated.append(entry)
        return validated if validated else None
    except Exception:
        return None


def _strip_directive_blocks(text: str) -> str:
    """Remove internal JSON directive blocks (meal-log arrays, reservation
    objects) from a response before it is stored/displayed.  Parsing happens on
    the raw response first; this only affects what the user sees, so the JSON can
    never leak into the chat regardless of how the model fenced it."""
    # Fenced blocks, any language tag (```json, bare ```, ``` json, ```JSON)
    text = re.sub(r"```[\s\S]*?```", "", text)
    # Unfenced meal-log array on its own line(s)
    text = re.sub(r"(?m)^\s*\[\s*\{[\s\S]*?\}\s*\]\s*$", "", text)
    # Unfenced reservation object on its own line(s)
    text = re.sub(r"(?m)^\s*\{[\s\S]*?reservation_action[\s\S]*?\}\s*$", "", text)
    # Unfenced workout directive object
    text = re.sub(r"(?m)^\s*\{[^\n]*\"workout_action\"[\s\S]*?\}\s*$", "", text)
    return text.strip()


def _normalize_response_headers(text: str) -> str:
    """Enforce short mobile-friendly table column headers in AI responses.

    Deterministic post-processing so header format is correct regardless of
    model drift.  Applied line-by-line during streaming so corrections appear
    before the full response is assembled.
    """
    for pattern, replacement in _HEADER_FIXES:
        text = pattern.sub(replacement, text)
    return text


# ---------------------------------------------------------------------------
# API Routes
# ---------------------------------------------------------------------------

@app.get("/")
async def index():
    return FileResponse("index.html", headers={"Cache-Control": "no-cache"})


@app.get("/api/version")
async def version():
    commit = os.environ.get("RENDER_GIT_COMMIT", "")
    short  = commit[:7] if commit else "local"
    return {"commit": short}


@app.get("/api/dashboard")
async def dashboard(user_id: str = Query(DEFAULT_USER)):
    uid = user_id if user_id in USER_CONFIGS else DEFAULT_USER
    schedule       = _cached(f"schedule_{uid}",       600,  lambda: _read_fasting_schedule(uid))
    goals          = _cached(f"goals_{uid}",          600,  lambda: _read_user_goals(uid))
    today_logs     = _cached(f"today_logs_{uid}",      60,  lambda: _read_today_logs(uid))
    lowest_weight  = _cached(f"lowest_weight_{uid}", 3600,  lambda: _read_lowest_weight(uid),  empty_ttl=30)
    weight_history = _cached(f"weight_history_{uid}", 3600, lambda: _read_weight_history(uid), empty_ttl=30)

    # Today's totals
    cals    = sum(l["calories"] for l in today_logs)
    protein = sum(l["protein"]  for l in today_logs)
    density = f"{(protein / cals * 100):.1f}%" if cals else "0.0%"

    fasting_status, target_ts = get_fasting_status(schedule)

    # Past days are cached per date; today's total comes from the fresher logs.
    today = datetime.now(EASTERN).date()
    daily_cals = dict(_cached(f"daily_cals_{uid}_{today}", 600,
                              lambda: _read_daily_calories(uid), empty_ttl=30))
    daily_cals[today] = cals
    streak = calculate_logging_streak(daily_cals, schedule, goals["calories"], today)

    return {
        "streak":         streak,
        "cals":           cals,
        "protein":        protein,
        "density":        density,
        "goals":          goals,
        "mode":           goals.get("mode", DEFAULT_MODE),
        "lowest_weight":  lowest_weight,
        "weight_history": weight_history,
        "fasting_status": fasting_status,
        "target_ts":      target_ts,
    }


@app.get("/api/logs/today")
async def logs_today(user_id: str = Query(DEFAULT_USER)):
    uid = user_id if user_id in USER_CONFIGS else DEFAULT_USER
    today_logs = _cached(f"today_logs_{uid}", 60,  lambda: _read_today_logs(uid))
    schedule   = _cached(f"schedule_{uid}",   600, lambda: _read_fasting_schedule(uid))
    now        = datetime.now(EASTERN)
    day_sched  = schedule.get(now.strftime("%A"), {"start": None, "end": None})

    result = []
    for l in today_logs:
        entry = {k: v for k, v in l.items() if k != "timestamp"}
        entry["time"] = l["timestamp"].strftime("%H:%M") if isinstance(l.get("timestamp"), datetime) else ""
        entry["ts"]   = l["timestamp"].strftime("%Y-%m-%d %H:%M:%S") if isinstance(l.get("timestamp"), datetime) else ""
        # Pre-compute position % for timeline rendering on the client
        if day_sched["start"] and day_sched["end"]:
            try:
                s = datetime.strptime(day_sched["start"], "%H:%M").time()
                e = datetime.strptime(day_sched["end"],   "%H:%M").time()
                ts_t = l["timestamp"].time() if isinstance(l.get("timestamp"), datetime) else None
                if ts_t:
                    total = (datetime.combine(now.date(), e) - datetime.combine(now.date(), s)).total_seconds()
                    elapsed = (datetime.combine(now.date(), ts_t) - datetime.combine(now.date(), s)).total_seconds()
                    entry["pos_pct"] = max(0.0, min(100.0, (elapsed / total) * 100)) if total > 0 else 0.0
                else:
                    entry["pos_pct"] = 50.0
            except Exception:
                entry["pos_pct"] = 50.0
        else:
            entry["pos_pct"] = 50.0
        result.append(entry)

    # Also return window info for progress marker
    window_info = {"start": day_sched["start"], "end": day_sched["end"]}
    return {"logs": result, "window": window_info}


def _window_pct(day_sched: dict, ts: datetime) -> float:
    """Position of `ts` along today's eating window, clamped to 0–100 (50 if no
    window).  Same math as /api/logs/today so workout tiles line up with meals."""
    try:
        s = datetime.strptime(day_sched["start"], "%H:%M").time()
        e = datetime.strptime(day_sched["end"], "%H:%M").time()
        total = (datetime.combine(ts.date(), e) - datetime.combine(ts.date(), s)).total_seconds()
        elapsed = (ts - datetime.combine(ts.date(), s)).total_seconds()
        return max(0.0, min(100.0, elapsed / total * 100)) if total > 0 else 0.0
    except Exception:
        return 50.0


@app.get("/api/workouts/today")
async def workouts_today(user_id: str = Query(DEFAULT_USER)):
    """Latest session today (for the Log-screen card) + timeline markers."""
    uid = user_id if user_id in USER_CONFIGS else DEFAULT_USER
    values   = _cached(f"workout_values_{uid}", 600, lambda: _read_workout_values(uid), empty_ttl=30)
    aliases  = _cached(f"exercise_aliases_{uid}", 600, lambda: _read_exercise_aliases(uid), empty_ttl=30)
    schedule = _cached(f"schedule_{uid}", 600, lambda: _read_fasting_schedule(uid))
    now = datetime.now(EASTERN).replace(tzinfo=None)
    rows = workouts.parse_rows(values) if values else []
    day_sched = schedule.get(now.strftime("%A"), {"start": None, "end": None})
    starts = workouts.session_starts(rows, _start_records(uid))
    markers = [{"pos_pct": _window_pct(day_sched, m["ts"]), "title": m["title"],
                "time": m["ts"].strftime("%H:%M")}
               for m in workouts.session_markers(rows, aliases, now, starts=starts)]
    weights = _cached(f"weight_history_{uid}", 3600, lambda: _read_weight_history(uid), empty_ttl=30)
    lb = weights[-1]["weight"] if weights else None
    return {"session": workouts.session_summary(rows, aliases, now, starts=starts), "markers": markers,
            "burn": workouts.todays_burn(rows, aliases, now, lb, starts=starts)}


def _workout_rows_and_aliases(uid: str):
    values  = _cached(f"workout_values_{uid}", 600, lambda: _read_workout_values(uid), empty_ttl=30)
    aliases = _cached(f"exercise_aliases_{uid}", 600, lambda: _read_exercise_aliases(uid), empty_ttl=30)
    return (workouts.parse_rows(values) if values else []), aliases


@app.get("/api/workouts/summary")
async def workouts_summary(user_id: str = Query(DEFAULT_USER)):
    """Train tab: this week's sessions + one card per exercise."""
    uid = user_id if user_id in USER_CONFIGS else DEFAULT_USER
    rows, aliases = _workout_rows_and_aliases(uid)
    return workouts.train_summary(rows, aliases, datetime.now(EASTERN).replace(tzinfo=None))


@app.get("/api/workouts/exercise")
async def workouts_exercise(name: str = Query(...), user_id: str = Query(DEFAULT_USER)):
    """Exercise detail sheet: chart series, history, PRs, aliases."""
    uid = user_id if user_id in USER_CONFIGS else DEFAULT_USER
    rows, aliases = _workout_rows_and_aliases(uid)
    detail = workouts.exercise_detail(rows, aliases, name, datetime.now(EASTERN).replace(tzinfo=None))
    if detail is None:
        raise HTTPException(status_code=404, detail="Unknown exercise")
    return detail


class RemapRequest(BaseModel):
    alias: str
    exercise: str
    user_id: str = DEFAULT_USER


class RenameRequest(BaseModel):
    exercise: str
    new_name: str
    user_id: str = DEFAULT_USER


_MAX_EXERCISE_NAME = 60


def _clean_exercise_name(raw: str) -> str:
    name = re.sub(r"\s+", " ", str(raw or "")).strip()
    if not name or len(name) > _MAX_EXERCISE_NAME or not workouts.alias_key(name):
        raise HTTPException(status_code=400, detail="Enter an exercise name (up to 60 characters).")
    return name


@app.post("/api/workouts/remap")
async def workouts_remap(req: RemapRequest):
    """Point one phrase at a different exercise.  Retroactive: every past row
    typed that way follows (identity is resolved at read time)."""
    uid = req.user_id if req.user_id in USER_CONFIGS else DEFAULT_USER
    key = workouts.alias_key(req.alias)
    if not key:
        raise HTTPException(status_code=400, detail="That phrase can't be used as an alias.")
    exercise = _clean_exercise_name(req.exercise)
    try:
        _write_alias_remaps(_get_sh(uid), {key: exercise}, datetime.now(EASTERN).strftime("%Y-%m-%d"), uid)
    except Exception as e:
        log.error("workouts_remap failed: %s", e)
        raise HTTPException(status_code=500, detail="Couldn't save the change. Try again.")
    return {"ok": True, "exercise": exercise}


@app.post("/api/workouts/rename")
async def workouts_rename(req: RenameRequest):
    """Rename an exercise (or merge it into an existing one) — all its phrases follow."""
    uid = req.user_id if req.user_id in USER_CONFIGS else DEFAULT_USER
    new_name = _clean_exercise_name(req.new_name)
    old = str(req.exercise or "").strip()
    if new_name == old:
        raise HTTPException(status_code=400, detail="That's already the name.")
    try:
        # Fresh reads: a rename must see every phrase, not a cached copy.
        rows = workouts.parse_rows(_read_workout_values(uid))
        aliases = _read_exercise_aliases(uid)
        if old not in workouts.canonical_names(rows, aliases):
            raise HTTPException(status_code=404, detail="Unknown exercise")
        pairs = workouts.rename_keys(rows, aliases, old, new_name)
        _write_alias_remaps(_get_sh(uid), pairs, datetime.now(EASTERN).strftime("%Y-%m-%d"), uid)
    except HTTPException:
        raise
    except Exception as e:
        log.error("workouts_rename failed: %s", e)
        raise HTTPException(status_code=500, detail="Couldn't save the change. Try again.")
    return {"ok": True, "exercise": new_name}


@app.get("/api/chat/history")
async def chat_history(user_id: str = Query(DEFAULT_USER)):
    uid = user_id if user_id in USER_CONFIGS else DEFAULT_USER
    msgs = _cached(f"chat_history_{uid}", 600, lambda: _read_persistent_chat(uid))
    return {"messages": msgs}


@app.delete("/api/chat/history")
async def clear_chat(user_id: str = Query(DEFAULT_USER)):
    uid = user_id if user_id in USER_CONFIGS else DEFAULT_USER
    try:
        sh = _get_sh(uid)
        ws = sh.worksheet(WS_CHAT_HISTORY)
        ws.clear()
        ws.append_row(["Timestamp", "Role", "Parts", "Mode"])
        _invalidate(f"chat_history_{uid}")
        return {"ok": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


class ReactRequest(BaseModel):
    target_ts: str
    emoji: str              # one of reactions.REACTIONS, or "" to remove the reaction
    user_id: str = DEFAULT_USER


def _store_reaction(uid: str, target_ts: str, emoji: str) -> bool:
    ok = bool(_log_chat_to_sheet("reaction", emoji, uid, extra={"target": target_ts}))
    _invalidate(f"chat_history_{uid}")
    return ok


@app.post("/api/chat/react")
async def chat_react(req: ReactRequest):
    """React to a coach message.  No AI call: the reaction is stored as a chat
    row and shows up as context on the coach's next turn."""
    uid = req.user_id if req.user_id in USER_CONFIGS else DEFAULT_USER
    emoji, target = req.emoji.strip(), req.target_ts.strip()
    if not reactions.valid_reaction(emoji):
        raise HTTPException(status_code=400, detail="Unsupported reaction.")
    if not reactions.TS_RE.match(target):
        raise HTTPException(status_code=400, detail="Bad message reference.")
    history = _cached(f"chat_history_{uid}", 600, lambda: _read_persistent_chat(uid))
    if not any(m["role"] == "assistant" and m["timestamp"] == target for m in history):
        raise HTTPException(status_code=404, detail="That message isn't available to react to.")
    if not _store_reaction(uid, target, emoji):
        raise HTTPException(status_code=500, detail="Couldn't save the reaction. Try again.")
    return {"ok": True, "emoji": emoji}


class DeleteLogsRequest(BaseModel):
    timestamps: list[str]
    user_id: str = DEFAULT_USER


@app.post("/api/logs/delete")
async def delete_logs(req: DeleteLogsRequest):
    uid = req.user_id if req.user_id in USER_CONFIGS else DEFAULT_USER
    try:
        sh = _get_sh(uid)
        ws = sh.sheet1
        values = ws.get_all_values()
        ts_set = set(req.timestamps)
        rows_to_delete = []
        deleted_items = []
        for i, row in enumerate(values):
            if i == 0:
                continue  # skip header
            if not row:
                continue
            if str(row[0]).strip() in ts_set:
                rows_to_delete.append(i + 1)  # gspread rows are 1-based
                deleted_items.append({
                    "item":     str(row[1]) if len(row) > 1 else "",
                    "calories": int(float(row[2])) if len(row) > 2 and row[2] else 0,
                    "protein":  int(float(row[3])) if len(row) > 3 and row[3] else 0,
                })
        if not rows_to_delete:
            return {"ok": True, "deleted": 0}
        for row_idx in sorted(rows_to_delete, reverse=True):
            ws.delete_rows(row_idx)
        _invalidate(f"today_logs_{uid}")
        _invalidate(f"trailing_7_{uid}")
        # Inject a context message into chat history so the AI stays aware
        if deleted_items:
            items_str = ", ".join(
                f"{d['item']} ({d['calories']} cal / {d['protein']}g)"
                for d in deleted_items
            )
            new_logs  = _read_today_logs(uid)
            new_cals  = sum(l["calories"] for l in new_logs)
            new_prot  = sum(l["protein"]  for l in new_logs)
            new_dens  = f"{(new_prot / new_cals * 100):.1f}%" if new_cals else "0.0%"
            ctx_msg = (
                f"[System: User removed the following items from today's log via the log manager: "
                f"{items_str}. Updated day totals: {new_cals} cal / {new_prot}g protein / {new_dens} density.]"
            )
            _log_chat_to_sheet("user", ctx_msg, uid)
            _invalidate(f"chat_history_{uid}")
        return {"ok": True, "deleted": len(rows_to_delete)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/chat")
async def chat(
    text:    str        = Form(...),
    image:   UploadFile = File(None),
    user_id: str        = Form(DEFAULT_USER),
):
    uid = user_id if user_id in USER_CONFIGS else DEFAULT_USER

    # A lone reaction emoji from the phone's emoji keyboard is a reaction to the
    # coach's last message, not a chat message: store it and skip the AI call.
    reaction = reactions.normalize_reaction(text)
    if reaction and not (image and image.filename):
        chat_rows = _cached(f"chat_history_{uid}", 600, lambda: _read_persistent_chat(uid))
        prev = next((m for m in reversed(chat_rows) if m["role"] == "assistant"), None)
        if prev and _store_reaction(uid, prev["timestamp"], reaction):
            event = {"done": True, "reaction": reaction, "target_ts": prev["timestamp"],
                     "logged": [], "workout": None}

            async def reaction_only():
                yield f"data: {json.dumps(event)}\n\n"

            return StreamingResponse(reaction_only(), media_type="text/event-stream",
                                     headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    schedule     = _cached(f"schedule_{uid}",     600, lambda: _read_fasting_schedule(uid))
    goals        = _cached(f"goals_{uid}",        600, lambda: _read_user_goals(uid))
    today_logs   = _cached(f"today_logs_{uid}",    60, lambda: _read_today_logs(uid))
    custom_instr = _cached(f"custom_instr_{uid}", 600, lambda: _read_custom_instructions(uid))
    history      = _cached(f"chat_history_{uid}", 600, lambda: _read_persistent_chat(uid))
    trailing     = _cached(f"trailing_7_{uid}",   600, lambda: _read_trailing_7_days(uid))
    food_memory  = _cached(f"food_memory_{uid}",  600, lambda: _read_food_memory(uid))
    recent_items = _cached(f"recent_items_{uid}", 600, lambda: _read_recent_items(uid))
    planned_meal = _cached(f"planned_meal_{uid}",  60, lambda: _read_planned_meal(uid))

    cals    = sum(l["calories"] for l in today_logs)
    protein = sum(l["protein"]  for l in today_logs)
    density = f"{(protein / cals * 100):.1f}%" if cals else "0.0%"
    today_stats = {"cals": cals, "protein": protein, "density": density}

    active_mode = goals.get("mode", DEFAULT_MODE)
    system_prompt = build_system_prompt(
        schedule, goals, custom_instr,
        today_stats=today_stats,
        today_logs=today_logs,
        weekly_summary=trailing,
        user_message=text,
        mode=active_mode,
        user_id=uid,
        food_memory=food_memory,
        recent_items=recent_items,
        planned_meal=planned_meal,
    )

    # Workout mode: append the workout section + server-computed history
    # snapshot only when this turn looks workout-related.
    aliases = _cached(f"exercise_aliases_{uid}", 600, lambda: _read_exercise_aliases(uid))
    _note_workout_start(text, uid)
    workout_turn = _is_workout_turn(text, history, aliases)
    if workout_turn:
        w_values = _cached(f"workout_values_{uid}", 600, lambda: _read_workout_values(uid))
        w_rows = workouts.parse_rows(w_values) if w_values else []
        w_now = datetime.now(EASTERN).replace(tzinfo=None)
        system_prompt += workouts.build_workout_prompt(
            workouts.build_snapshot(w_rows, aliases, w_now),
            sorted(workouts.canonical_names(w_rows, aliases)),
        )
        records = _start_records(uid)
        sess = workouts.latest_session_rows(w_rows, w_now)
        started = workouts.pending_start(w_rows, records, w_now) or (
            sess and workouts.session_starts(w_rows, records).get(sess[0]["session"]))
        if started:
            system_prompt += f"\n#### Workout start on record today: {workouts.fmt_clock(started)}\n"

    if workouts.workout_over_signal(text):
        system_prompt += (
            "\n\n### WORKOUT ENDED\n"
            "The user just finished their workout. Reply briefly. The server will append the calorie-burn "
            "estimate after your reply, so do NOT state, estimate or compare calories burned yourself.\n")

    # Read image bytes if provided
    image_bytes = None
    if image and image.filename:
        image_bytes = await image.read()

    # Log user message to sheet
    user_content = []
    if image_bytes:
        user_content.append("📷 *Photo attached*")
    user_content.append(text)
    _log_chat_to_sheet("user", user_content, uid)
    _invalidate(f"chat_history_{uid}")

    async def generate():
        full_response = ""
        meal_log = None
        models = [PRIMARY_MODEL, SECONDARY_MODEL, STABLE_MODEL]

        for model_id in models:
            try:
                session = _make_chat_session(model_id, system_prompt, history)
                # Build message parts
                parts = []
                if image_bytes:
                    parts.append(genai.types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg"))
                parts.append(genai.types.Part.from_text(text=text))

                # Stream tokens with line-level header normalization (Fix B).
                # Tokens are buffered until a newline boundary so the regex
                # can reliably match full column-header lines before delivery.
                _line_buf = ""
                for chunk in session.send_message_stream(parts):
                    token = ""
                    try:
                        for part in chunk.candidates[0].content.parts:
                            if hasattr(part, "text") and part.text and not getattr(part, "thought", False):
                                token += part.text
                    except Exception:
                        try:
                            token = chunk.text or ""
                        except Exception:
                            token = ""
                    if token:
                        _line_buf += token
                        # Flush complete lines with normalization applied
                        while "\n" in _line_buf:
                            _line, _line_buf = _line_buf.split("\n", 1)
                            if workouts.is_burn_line(_line):
                                continue
                            _corrected = _normalize_response_headers(_line)
                            full_response += _corrected + "\n"
                            yield f"data: {json.dumps({'token': _corrected + chr(10)})}\n\n"

                # Flush any remaining partial line
                if _line_buf and not workouts.is_burn_line(_line_buf):
                    _corrected = _normalize_response_headers(_line_buf)
                    full_response += _corrected
                    yield f"data: {json.dumps({'token': _corrected})}\n\n"

                break  # success — don't try next model

            except Exception as e:
                err_str = str(e).lower()
                is_retryable = any(x in err_str for x in ["503", "unavailable", "429", "resource_exhausted"])
                if is_retryable and model_id != models[-1]:
                    continue  # try next model
                yield f"data: {json.dumps({'error': str(e)})}\n\n"
                return

        # Parse meal log JSON from response (uses the RAW response with directives)
        meal_log = _parse_meal_log(full_response)
        workout_directive = workouts.parse_workout_directive(full_response)
        if meal_log and workout_directive:
            # One type per message: a mixed food+exercise turn logs nothing.
            log.warning("chat: model emitted both food and workout directives — logging neither")
            meal_log, workout_directive = None, None

        # "End workout" / "done with my workout" with no numbers can't be a set log.
        if (workout_directive and "error" not in workout_directive
                and workout_directive["action"] == "log"
                and workouts.workout_over_signal(text) and not workouts.has_digits(text)):
            log.warning("chat: ignored a workout log block on an end-of-workout message")
            workout_directive = None

        # --- Workout log / correction / deletion / remap ---
        # Applied before the reply is stored so a save failure can be appended
        # to it: the user sees it, and the coach sees it in history next turn.
        workout_result, workout_error = None, None
        if workout_directive and "error" in workout_directive:
            workout_error = workout_directive["error"]
        elif workout_directive and workout_directive["action"] == "set_start":
            new_start, reason = _set_workout_start(workout_directive, uid)
            if new_start:
                workout_result = {"action": "set_start", "entries": []}
                notice = f"\n\n⏱️ **Workout start set to {workouts.fmt_clock(new_start)}.**"
                if not workouts.workout_over_signal(text):
                    notice += _workout_burn_notice(uid, history, recalculate=True)
            else:
                notice = f"\n\n⚠️ **Start time not changed** — {reason}."
            full_response += notice
            yield f"data: {json.dumps({'token': notice})}\n\n"
        elif workout_directive:
            workout_result = _apply_workout_directive(workout_directive, uid, text)
            if workout_result is None:
                workout_error = "it couldn't be written to the sheet"
            elif workout_result.get("skipped"):
                names = ", ".join(workout_result["skipped"])
                notice = (f"\n\nℹ️ **Already logged** — skipped repeated sets for {names}. "
                          "If you did them again, send the numbers.")
                full_response += notice
                yield f"data: {json.dumps({'token': notice})}\n\n"
            if workout_result and workout_result.get("held"):
                notice = workouts.stage_notice(workout_result["held"])
                full_response += notice
                yield f"data: {json.dumps({'token': notice})}\n\n"
        if workout_error:
            log.warning("chat: workout not saved: %s", workout_error)
            notice = f"\n\n⚠️ **Workout not saved** — {workout_error}. Please resend it."
            full_response += notice
            yield f"data: {json.dumps({'token': notice})}\n\n"

        # End of workout: append the server-computed calorie estimate.
        if workouts.workout_over_signal(text):
            burn = _workout_burn_notice(uid, history)
            if burn:
                full_response += burn
                yield f"data: {json.dumps({'token': burn})}\n\n"

        # Log a display-clean copy to history — directive blocks (meal-log array,
        # reservation object) are stripped so raw JSON never sits in the chat
        # sheet or feeds back into a later turn's history. Parsing above and the
        # reservation handling below still use the intact full_response.
        # Tag the coach's reply as a workout turn (a food log in a workout-mode
        # turn means the model took the food path) so a follow-up like "yes" or
        # "that was actually 110" keeps workout context next message.
        coach_mode = "workout" if workout_turn and not meal_log else ""
        assistant_ts = _log_chat_to_sheet("assistant", _strip_directive_blocks(full_response), uid, mode=coach_mode)
        _invalidate(f"chat_history_{uid}")

        # Write meal entries to sheet
        logged_items = []
        if meal_log:
            for entry in meal_log:
                replaces = entry.get("replaces")
                if replaces:
                    # Correction flow: overwrite the most recent matching row
                    old = _replace_log_entry(
                        replaces,
                        entry["item"],
                        int(entry.get("calories", 0)),
                        int(entry.get("protein", 0)),
                        str(entry.get("density", "0.0%")),
                        str(entry.get("emoji", "🍽️")),
                        uid,
                    )
                    if old is not None:
                        logged_items.append({**entry, "_replaced": old})
                        continue
                    # No match found — fall through to normal append
                ok = _log_to_sheet(
                    entry["item"],
                    int(entry.get("calories", 0)),
                    int(entry.get("protein", 0)),
                    str(entry.get("density", "0.0%")),
                    str(entry.get("emoji", "🍽️")),
                    uid,
                    logged_at=entry.get("logged_at"),  # optional "HH:MM", same-day only
                )
                if ok:
                    logged_items.append(entry)

        # --- Meal reservation (block-out) handling ---
        # 1) Auto-release an active reservation when the planned meal is logged,
        #    so the block-out isn't double-counted against today's totals.
        if logged_items:
            active_res = _read_planned_meal(uid)
            if active_res:
                for e in logged_items:
                    if e.get("consumes_reservation") or _looks_like_reserved(e, active_res):
                        _clear_planned_meal(uid)
                        break
        # 2) Apply an explicit set/clear directive emitted by the model.
        directive = _parse_reservation(full_response)
        if directive:
            action = str(directive.get("reservation_action", "set")).lower()
            if action == "clear":
                _clear_planned_meal(uid)
            elif action == "set":
                _write_planned_meal(
                    str(directive.get("reserved_item", "Planned meal")),
                    int(directive.get("reserved_calories", 0)),
                    int(directive.get("reserved_protein", 0)),
                    uid,
                )

        # --- Workout log / correction / deletion ---
        yield f"data: {json.dumps({'done': True, 'logged': logged_items, 'workout': workout_result, 'assistant_ts': assistant_ts})}\n\n"

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/goals")
async def get_goals(user_id: str = Query(DEFAULT_USER)):
    uid = user_id if user_id in USER_CONFIGS else DEFAULT_USER
    return _cached(f"goals_{uid}", 600, lambda: _read_user_goals(uid))


@app.post("/api/goals")
async def save_goals(
    calories: int = Form(...),
    protein:  int = Form(...),
    mode:     str = Form(DEFAULT_MODE),
    user_id:  str = Form(DEFAULT_USER),
):
    uid = user_id if user_id in USER_CONFIGS else DEFAULT_USER
    clean_mode = mode.strip().lower()
    if clean_mode not in (MODE_CUT, MODE_BULK):
        clean_mode = DEFAULT_MODE
    try:
        sh = _get_sh(uid)
        try:
            ws = sh.worksheet(WS_USER_GOALS)
        except gspread.WorksheetNotFound:
            ws = sh.add_worksheet(title=WS_USER_GOALS, rows="10", cols="2")
        ws.clear()
        ws.append_row(["Metric", "Value"])
        ws.append_row(["Calories", calories])
        ws.append_row(["Protein", protein])
        ws.append_row(["Mode", clean_mode])
        _invalidate(f"goals_{uid}")
        return {"ok": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/schedule")
async def get_schedule(user_id: str = Query(DEFAULT_USER)):
    uid = user_id if user_id in USER_CONFIGS else DEFAULT_USER
    return _cached(f"schedule_{uid}", 600, lambda: _read_fasting_schedule(uid))


@app.post("/api/schedule")
async def save_schedule(body: dict, user_id: str = Query(DEFAULT_USER)):
    uid = user_id if user_id in USER_CONFIGS else DEFAULT_USER
    try:
        sh = _get_sh(uid)
        try:
            ws = sh.worksheet(WS_FASTING_SCHEDULE)
        except gspread.WorksheetNotFound:
            ws = sh.add_worksheet(title=WS_FASTING_SCHEDULE, rows="10", cols="5")
        ws.clear()
        ws.append_row(["DayOfWeek", "WindowStart", "WindowEnd", "ProteinFloorOverride", "CalorieLidOverride"])
        for day, times in body.items():
            start_val   = times.get("start") or "Skip"
            end_val     = times.get("end")   or "Skip"
            protein_val = times.get("protein_override")
            calorie_val = times.get("calorie_override")
            ws.append_row([
                day, start_val, end_val,
                "" if protein_val in (None, "") else protein_val,
                "" if calorie_val in (None, "") else calorie_val,
            ])
        _invalidate(f"schedule_{uid}")
        return {"ok": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/analyze")
async def analyze(user_id: str = Query(DEFAULT_USER)):
    uid = user_id if user_id in USER_CONFIGS else DEFAULT_USER
    schedule = _cached(f"schedule_{uid}",    600, lambda: _read_fasting_schedule(uid))
    goals    = _cached(f"goals_{uid}",       600, lambda: _read_user_goals(uid))
    trailing = _cached(f"trailing_7_{uid}",  300, lambda: _read_trailing_7_days(uid))
    wow      = _cached(f"wow_{uid}",         300, lambda: _read_wow(uid))
    history  = _cached(f"log_history_{uid}", 300, lambda: _read_logs_history(10, uid))

    mode = goals.get("mode", DEFAULT_MODE)
    score, err, drivers = calculate_plan_effectiveness(
        pre_sh=_get_sh(uid), pre_goals=goals, pre_fasting=schedule, mode=mode,
    )

    return {
        "effectiveness": {"score": score, "error": err, "drivers": drivers},
        "trailing_7":    trailing,
        "wow":           wow,
        "log_history":   history,
        "schedule":      schedule,
        "mode":          mode,
    }


@app.post("/api/effectiveness/sync")
async def effectiveness_sync(user_id: str = Query(DEFAULT_USER)):
    uid      = user_id if user_id in USER_CONFIGS else DEFAULT_USER
    schedule = _cached(f"schedule_{uid}", 600, lambda: _read_fasting_schedule(uid))
    goals    = _cached(f"goals_{uid}",    600, lambda: _read_user_goals(uid))
    mode     = goals.get("mode", DEFAULT_MODE)
    sh       = _get_sh(uid)
    # Run in a thread pool so it doesn't block the event loop
    await asyncio.get_event_loop().run_in_executor(
        None,
        lambda: sync_plan_effectiveness_logs(
            force_resync=True, goals=goals, fasting=schedule, mode=mode, pre_sh=sh,
        )
    )
    return {"ok": True}


@app.get("/api/debug/weight")
async def debug_weight(user_id: str = Query(DEFAULT_USER)):
    """Temporary debug endpoint — shows raw Weight_Logs sheet state."""
    uid = user_id if user_id in USER_CONFIGS else DEFAULT_USER
    try:
        sh = _get_sh(uid)
        try:
            ws = sh.worksheet(WS_WEIGHT_LOGS)
        except Exception as e:
            return {"error": f"worksheet not found: {e}", "ws_name": WS_WEIGHT_LOGS}
        raw = ws.get_all_records()
        # Show column headers and first/last few rows
        headers = list(raw[0].keys()) if raw else []
        sample  = raw[:3] + (raw[-3:] if len(raw) > 6 else [])
        # Also run the actual parse so we can see what's produced
        _invalidate(f"weight_history_{uid}")
        _invalidate(f"lowest_weight_{uid}")
        parsed_history = _read_weight_history(uid)
        parsed_lowest  = _read_lowest_weight(uid)
        return {
            "ws_name":        WS_WEIGHT_LOGS,
            "row_count":      len(raw),
            "headers":        headers,
            "sample_rows":    sample,
            "parsed_history": parsed_history,
            "parsed_lowest":  parsed_lowest,
            "parse_count":    len(parsed_history),
        }
    except Exception as e:
        return {"error": str(e)}
