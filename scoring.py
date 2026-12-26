"""Plan Effectiveness scoring engine for RatioTen.

Public API
----------
calculate_plan_effectiveness(calc_date, pre_sh, pre_goals, pre_fasting, demo_mode)
    → (score | None, error_msg | None, drivers | None)

sync_plan_effectiveness_logs(force_resync, goals, fasting, demo_mode)
    → None  (writes results back to Google Sheets)

All magic numbers come from constants.py so thresholds are self-documenting
and easy to tune.  Errors are emitted through Python's logging module
(visible in Streamlit Cloud logs) instead of a local flat file.
"""
from __future__ import annotations

import logging
import math
import time
import traceback
from datetime import datetime, timedelta
from typing import Any

import gspread
import pandas as pd

from constants import (
    ADHERENCE_MAX_POINTS,
    BULK_CAL_FLOOR_BUFFER,
    BULK_CAL_FULL_POINTS,
    BULK_CAL_PARTIAL_POINTS,
    BULK_CAL_SURPLUS_MAX,
    BULK_WEIGHT_GAIN_EXCESS,
    BULK_WEIGHT_GAIN_SWEET_MAX,
    BULK_WEIGHT_GAIN_SWEET_MIN,
    BULK_WEIGHT_LOSS_PENALTY,
    BULK_WEIGHT_SCORE_BASE,
    BULK_WEIGHT_SCORE_MULTIPLIER,
    CAL_FULL_POINTS,
    CAL_PARTIAL_POINTS,
    CALORIE_PARTIAL_BUFFER,
    CALORIE_TARGET_BUFFER,
    DEFAULT_MODE,
    EASTERN,
    LOGGING_MIN_FRACTION,
    MIN_DAYS_FOR_SCORE,
    MIN_WEIGH_INS_FOR_SCORE,
    MODE_BULK,
    MODE_CUT,
    PROTEIN_FLOOR_FULL_HOURS,
    PROTEIN_FLOOR_MIN_FRACTION,
    PROTEIN_FLOOR_MIN_HOURS,
    PROTEIN_FULL_POINTS,
    PROTEIN_PARTIAL_POINTS,
    SCORE_APPEND_SLEEP,
    SCORE_BACKFILL_DAYS,
    SCORE_FORCE_BACKFILL_DAYS,
    SCORE_MAX,
    SCORE_MAX_DAYS_PER_RUN,
    SCORE_MIN,
    SCORE_WINDOW_DAYS,
    TIMING_BUFFER_HOURS,
    TIMING_FULL_POINTS,
    BULK_TIMING_BUFFER_HOURS,
    BULK_TIMING_PARTIAL_POINTS,
    WEIGHT_GAIN_PENALTY,
    WEIGHT_GAIN_PENALTY_THRESHOLD,
    WEIGHT_LOSS_FULL_THRESHOLD,
    WEIGHT_MAX_POINTS,
    WEIGHT_SCORE_BASE,
    WEIGHT_SCORE_MULTIPLIER,
    WS_PLAN_EFFECTIVENESS,
    WS_WEIGHT_LOGS,
)
from sheets_client import open_sheet

log = logging.getLogger(__name__)


def compute_eating_hours(sched: dict) -> float:
    """Return the eating-window length in hours for a single day's schedule entry.

    ``sched`` is a ``{"start": "HH:MM"|None, "end": "HH:MM"|None}`` dict. A
    missing start/end means a full fast/skip day (0.0 hours).
    """
    if not (sched.get("start") and sched.get("end")):
        return 0.0
    try:
        start_t = datetime.strptime(sched["start"], "%H:%M")
        end_t = datetime.strptime(sched["end"], "%H:%M")
        hours = (end_t - start_t).total_seconds() / 3600.0
        if hours < 0:
            hours += 24.0  # cross-midnight window
        return hours
    except Exception:
        return 8.0


def compute_dynamic_protein_floor(eating_hours: float, target_protein: float) -> float:
    """Scale the protein floor down for shorter eating windows (e.g. OMAD).

    Full floor applies at/above ``PROTEIN_FLOOR_FULL_HOURS``; below
    ``PROTEIN_FLOOR_MIN_HOURS`` the floor drops to ``PROTEIN_FLOOR_MIN_FRACTION``
    of the goal (or 0 for a full fast). Linearly interpolated in between.
    """
    if eating_hours >= PROTEIN_FLOOR_FULL_HOURS:
        return target_protein
    if eating_hours <= PROTEIN_FLOOR_MIN_HOURS:
        return 0.0 if eating_hours == 0.0 else target_protein * PROTEIN_FLOOR_MIN_FRACTION
    fraction = PROTEIN_FLOOR_MIN_FRACTION + (
        (eating_hours - PROTEIN_FLOOR_MIN_HOURS)
        / (PROTEIN_FLOOR_FULL_HOURS - PROTEIN_FLOOR_MIN_HOURS)
    ) * (1.0 - PROTEIN_FLOOR_MIN_FRACTION)
    return target_protein * fraction


def calculate_logging_streak(
    daily_cals: dict,
    schedule: dict,
    calorie_target: float,
    today: "datetime.date",
) -> dict:
    """Consecutive days with at least LOGGING_MIN_FRACTION of the calorie target logged.

    *daily_cals* maps date → calories logged.  Today counts once it qualifies and
    never breaks the streak while still in progress.  A scheduled fasting day is
    passed over unless it qualifies.

    Returns ``{"days", "today_done", "rest_day", "needed", "week", "today_idx"}``;
    *week* is Monday–Sunday of the current week, each "done", "rest" or "".
    """
    def day_info(day):
        sched = schedule.get(day.strftime("%A"), {"start": None, "end": None})
        override = sched.get("calorie_override")
        target = float(override) if override is not None else float(calorie_target)
        minimum = math.ceil(round(target * LOGGING_MIN_FRACTION, 6))
        cals = daily_cals.get(day, 0)
        rest = compute_eating_hours(sched) == 0.0
        return cals > 0 and cals >= minimum, rest, max(0, minimum - int(cals))

    today_done, rest_day, needed = day_info(today)
    days = 1 if today_done else 0
    day = today - timedelta(days=1)
    first = min(daily_cals, default=today)
    while day >= first:
        done, rest, _ = day_info(day)
        if done:
            days += 1
        elif not rest:
            break
        day -= timedelta(days=1)

    monday = today - timedelta(days=today.weekday())
    week = []
    for i in range(7):
        done, rest, _ = day_info(monday + timedelta(days=i))
        week.append("done" if done else "rest" if rest else "")

    return {"days": days, "today_done": today_done, "rest_day": rest_day, "needed": needed,
            "week": week, "today_idx": today.weekday()}


def calculate_plan_effectiveness(
    calc_date: "datetime.date | None" = None,
    pre_sh: "gspread.Spreadsheet | None" = None,
    pre_goals: "dict | None" = None,
    pre_fasting: "dict | None" = None,
    demo_mode: bool = False,
    mode: str = DEFAULT_MODE,
) -> "tuple[float | None, str | None, dict | None]":
    """Compute a plan effectiveness score (1–10) for the 14-day window ending on *calc_date*.

    Returns
    -------
    (score, error_message, drivers)
        *score* is ``None`` when there is insufficient data.
        *drivers* may be populated even when *score* is ``None`` (partial data).
    """
    try:
        if calc_date is None:
            calc_date = datetime.now(EASTERN).date() - timedelta(days=1)

        # --- Demo Mode ---
        if demo_mode:
            drivers: dict[str, Any] = {
                "adherent_days": 11,
                "total_days": 13,
                "avg_density": 10.8,
                "weight_shift": 1.4,
            }
            return 8.7, None, drivers

        if pre_goals is None:
            return None, "pre_goals is required", None
        if pre_fasting is None:
            return None, "pre_fasting is required", None

        sh = pre_sh if pre_sh is not None else open_sheet()
        goals = pre_goals
        fasting_schedule = pre_fasting

        is_bulk = mode == MODE_BULK
        target_cals = int(goals.get("calories", 1500))
        weight_delta = 0.0

        thirteen_days_ago = calc_date - timedelta(days=SCORE_WINDOW_DAYS - 1)
        seven_days_ago = calc_date - timedelta(days=6)

        # -----------------------------------------------------------------
        # 1. Food Logs
        # -----------------------------------------------------------------
        try:
            food_ws = sh.sheet1
            values = food_ws.get_all_values()
            if not values or len(values) <= 1:
                return None, "No food log data found.", None

            headers = values[0]
            col_map = {h.strip(): i for i, h in enumerate(headers)}
            date_idx = col_map.get("Date", 0)
            cal_idx = col_map.get("Calories", 2)
            prot_idx = col_map.get("Protein", 3)
            # Mode column: use header if present, otherwise fall back to col 7
            # (mode was added as the 8th column before the header was updated)
            mode_idx = col_map.get("Mode", 7)

            daily_data: dict = {}
            current_mode_days: set = set()  # days with ≥1 log stamped with the current mode

            for row in values[1:]:
                try:
                    if len(row) <= max(date_idx, cal_idx, prot_idx):
                        continue
                    dt = pd.to_datetime(row[date_idx])
                    log_date = dt.date()
                    if log_date < thirteen_days_ago or log_date > calc_date:
                        continue
                    cals = float(row[cal_idx]) if row[cal_idx] else 0.0
                    prot = float(row[prot_idx]) if row[prot_idx] else 0.0

                    # Determine mode for this row; legacy rows without a stamp default to cut
                    if mode_idx is not None and len(row) > mode_idx and row[mode_idx].strip():
                        row_mode = row[mode_idx].strip().lower()
                    else:
                        row_mode = MODE_CUT
                    if row_mode == mode:
                        current_mode_days.add(log_date)

                    if log_date not in daily_data:
                        daily_data[log_date] = {"cals": 0.0, "prot": 0.0, "logs": []}
                    daily_data[log_date]["cals"] += cals
                    daily_data[log_date]["prot"] += prot
                    daily_data[log_date]["logs"].append(dt)
                except Exception:
                    continue

            # In bulk mode, scope evaluation to the active mode window so
            # cut-mode days don't contaminate bulk scoring.
            mode_start_date = (
                min(current_mode_days)
                if (is_bulk and current_mode_days)
                else thirteen_days_ago
            )
            mode_midpoint = mode_start_date + timedelta(
                days=max(1, (calc_date - mode_start_date).days // 2)
            )

            # Fill missing days within the active mode window only
            for i in range(SCORE_WINDOW_DAYS):
                eval_date = calc_date - timedelta(days=i)
                if eval_date < mode_start_date:
                    continue  # outside mode window — don't fill
                if eval_date not in daily_data:
                    day_name = eval_date.strftime("%A")
                    sched = fasting_schedule.get(day_name, {"start": None, "end": None})
                    is_fasting_day = not (sched["start"] and sched["end"])
                    daily_data[eval_date] = {
                        "cals": 0.0,
                        "prot": 0.0,
                        "logs": [],
                        "is_missing": not is_fasting_day,
                    }

            total_days_eval = sum(1 for d in daily_data if d >= mode_start_date) or 1
            adherence_score_total = 0.0
            sum_cals = 0.0
            sum_prot = 0.0
            daily_breakdown: dict = {}

            for eval_date, nums in daily_data.items():
                if eval_date < mode_start_date:
                    continue  # before mode window
                # Skip days that have food logs but belong to a different mode
                if not nums.get("is_missing", False) and eval_date not in current_mode_days:
                    continue
                day_name = eval_date.strftime("%A")
                sched = fasting_schedule.get(day_name, {"start": None, "end": None})

                # Determine eating-window hours
                eating_hours = compute_eating_hours(sched)

                # Dynamic protein floor — an explicit per-day override takes
                # precedence over the eating-window formula.
                target_protein = float(goals.get("protein", 150))
                protein_override = sched.get("protein_override")
                dynamic_floor = (
                    float(protein_override) if protein_override is not None
                    else compute_dynamic_protein_floor(eating_hours, target_protein)
                )

                # Calorie target — same override precedence, then the
                # existing mode-dependent buffer math applies around it.
                calorie_override = sched.get("calorie_override")
                day_target_cals = float(calorie_override) if calorie_override is not None else target_cals
                day_target_cal_limit = day_target_cals + CALORIE_TARGET_BUFFER

                sum_cals += nums["cals"]
                sum_prot += nums["prot"]

                # Calorie points (4 pts) — mode-dependent
                if eating_hours > 0 and nums["cals"] < day_target_cals * LOGGING_MIN_FRACTION:
                    # Under-logged (or blank) day: costs as much as blowing the lid.
                    # Scheduled fasting days are exempt.
                    cal_pts = 0.0
                elif is_bulk:
                    # Bulk: reward hitting a surplus range (target-100 to target+300)
                    cal_floor = day_target_cals - BULK_CAL_FLOOR_BUFFER
                    cal_ceiling = day_target_cals + BULK_CAL_SURPLUS_MAX
                    if cal_floor <= nums["cals"] <= cal_ceiling:
                        cal_pts = BULK_CAL_FULL_POINTS
                    elif nums["cals"] > cal_ceiling and nums["cals"] <= cal_ceiling + CALORIE_PARTIAL_BUFFER:
                        cal_pts = BULK_CAL_PARTIAL_POINTS  # slightly over surplus
                    elif nums["cals"] < cal_floor and nums["cals"] >= cal_floor - CALORIE_PARTIAL_BUFFER:
                        cal_pts = BULK_CAL_PARTIAL_POINTS  # slightly under target
                    else:
                        cal_pts = 0.0
                else:
                    # Cut: reward staying under the lid
                    if nums["cals"] <= day_target_cal_limit:
                        cal_pts = CAL_FULL_POINTS
                    elif nums["cals"] <= day_target_cal_limit + CALORIE_PARTIAL_BUFFER:
                        cal_pts = CAL_PARTIAL_POINTS
                    else:
                        cal_pts = 0.0

                # Protein points (4 pts)
                if nums["prot"] >= dynamic_floor:
                    prot_pts = PROTEIN_FULL_POINTS
                elif nums["prot"] >= dynamic_floor * 0.8:
                    prot_pts = PROTEIN_PARTIAL_POINTS
                else:
                    prot_pts = 0.0

                # Fasting timing points (2 pts)
                # Bulk mode: IF is secondary — use a wider buffer and award partial
                # credit (1 pt) even when outside the window rather than zero.
                buf_hours = BULK_TIMING_BUFFER_HOURS if is_bulk else TIMING_BUFFER_HOURS
                timing_pts = BULK_TIMING_PARTIAL_POINTS if is_bulk else 0.0

                if eating_hours == 0.0:
                    if nums["cals"] == 0:
                        timing_pts = TIMING_FULL_POINTS
                elif len(nums["logs"]) > 0:
                    try:
                        s_time = datetime.strptime(sched["start"], "%H:%M").time()
                        e_time = datetime.strptime(sched["end"], "%H:%M").time()
                        buf_start = (
                            datetime.combine(eval_date, s_time)
                            - timedelta(hours=buf_hours)
                        )
                        buf_end = (
                            datetime.combine(eval_date, e_time)
                            + timedelta(hours=buf_hours)
                        )
                        if buf_end < buf_start:
                            buf_end += timedelta(days=1)
                        all_in_window = all(
                            buf_start <= log_dt.replace(tzinfo=None) <= buf_end
                            for log_dt in nums["logs"]
                        )
                        if all_in_window:
                            timing_pts = TIMING_FULL_POINTS
                    except Exception:
                        timing_pts = TIMING_FULL_POINTS  # benefit of the doubt

                day_score = cal_pts + prot_pts + timing_pts
                adherence_score_total += day_score / 10.0
                daily_breakdown[eval_date] = {
                    "cal_pts": cal_pts,
                    "prot_pts": prot_pts,
                    "time_pts": timing_pts,
                    "day_score": day_score,
                }

            avg_density = (sum_prot / sum_cals * 100) if sum_cals > 0 else 0.0
            adherence_rate = adherence_score_total / total_days_eval

            drivers = {
                "adherent_days": round(adherence_score_total, 1),
                "total_days": total_days_eval,
                "avg_density": avg_density,
                "adherence_rate": adherence_rate,
                "daily_breakdown": daily_breakdown,
                "weight_shift": 0.0,
            }

            # Only count mode-matched logged days toward data coverage
            days_with_data = len(current_mode_days)
            drivers["logging_pct"] = (days_with_data / total_days_eval * 100) if total_days_eval > 0 else 0.0
            drivers["mode_days_in_window"] = len(current_mode_days)
            drivers["mode_window_target"] = SCORE_WINDOW_DAYS

            # Bulk mode: check for enough bulk-stamped days BEFORE the general data
            # check, so cut-mode history in the window doesn't trigger "Need 7+ days".
            if is_bulk and len(current_mode_days) < MIN_DAYS_FOR_SCORE:
                return (
                    None,
                    f"CALIBRATING:{len(current_mode_days)}:{MIN_DAYS_FOR_SCORE}",
                    drivers,
                )

            if days_with_data < MIN_DAYS_FOR_SCORE:
                return (
                    None,
                    f"Need {MIN_DAYS_FOR_SCORE}+ days of data. Have {days_with_data}.",
                    drivers,
                )

        except Exception as exc:
            return None, f"Error parsing food logs: {exc}", None

        # -----------------------------------------------------------------
        # 2. Weight Logs
        # -----------------------------------------------------------------
        try:
            try:
                weight_ws = sh.worksheet(WS_WEIGHT_LOGS)
            except gspread.WorksheetNotFound:
                return None, "Weight_Logs sheet not found.", drivers

            weight_records = weight_ws.get_all_records()
            if not weight_records:
                return None, "No weight data found.", drivers

            df_weight = pd.DataFrame(weight_records)
            col_map_w = {col.lower().strip(): col for col in df_weight.columns}
            date_col = next(
                (col_map_w[c] for c in ["date", "timestamp", "time"] if c in col_map_w),
                None,
            )
            weight_col = next(
                (
                    col_map_w[c]
                    for c in ["weight (lbs)", "weight", "lbs"]
                    if c in col_map_w
                ),
                None,
            )

            if not date_col or not weight_col:
                return (
                    None,
                    f"Weight_Logs columns not found. Got: {list(df_weight.columns)}",
                    drivers,
                )

            df_weight["Date"] = pd.to_datetime(
                df_weight[date_col], errors="coerce"
            ).dt.date
            df_weight["Weight"] = pd.to_numeric(df_weight[weight_col], errors="coerce")

            # Bulk: scope weight window to mode start so cut-period readings
            # don't contaminate the trend baseline.
            weight_window_start = mode_start_date if is_bulk else thirteen_days_ago
            weight_split        = mode_midpoint   if is_bulk else seven_days_ago

            df_recent = df_weight[
                (df_weight["Date"] >= weight_window_start)
                & (df_weight["Date"] <= calc_date)
            ].dropna(subset=["Weight"])

            if len(df_recent) < MIN_WEIGH_INS_FOR_SCORE:
                window_desc = f"{len(current_mode_days)}-day bulk" if is_bulk else "14-day"
                return (
                    None,
                    f"Need {MIN_WEIGH_INS_FOR_SCORE}+ weigh-ins in the {window_desc} window. Have {len(df_recent)}.",
                    drivers,
                )

            first_half  = df_recent[df_recent["Date"] <  weight_split]
            second_half = df_recent[df_recent["Date"] >= weight_split]

            if first_half.empty or second_half.empty:
                window_desc = "bulk" if is_bulk else "14-day"
                return (
                    None,
                    f"Need weigh-ins spread across both halves of the {window_desc} window.",
                    drivers,
                )

            weight_delta = float(first_half["Weight"].min()) - float(
                second_half["Weight"].min()
            )
            drivers["weight_shift"] = weight_delta

        except Exception as exc:
            return None, f"Error parsing weight logs: {exc}", drivers

        # -----------------------------------------------------------------
        # 3. Score Calculation — mode-dependent weight shift scoring
        # -----------------------------------------------------------------
        score = adherence_rate * ADHERENCE_MAX_POINTS

        if is_bulk:
            # Bulk mode: weight_delta is first_half_min - second_half_min
            # Negative delta = weight GAINED (good in bulk)
            weight_gain = -weight_delta  # flip sign: positive = gained
            if BULK_WEIGHT_GAIN_SWEET_MIN <= weight_gain <= BULK_WEIGHT_GAIN_SWEET_MAX:
                # Sweet spot — full points
                score += WEIGHT_MAX_POINTS
            elif weight_gain > BULK_WEIGHT_GAIN_SWEET_MAX:
                if weight_gain >= BULK_WEIGHT_GAIN_EXCESS:
                    # Excessive gain — partial credit only
                    score += BULK_WEIGHT_SCORE_BASE
                else:
                    # Above sweet spot but not excessive — scale down
                    frac = 1.0 - (weight_gain - BULK_WEIGHT_GAIN_SWEET_MAX) / (
                        BULK_WEIGHT_GAIN_EXCESS - BULK_WEIGHT_GAIN_SWEET_MAX
                    )
                    score += BULK_WEIGHT_SCORE_BASE + frac * (WEIGHT_MAX_POINTS - BULK_WEIGHT_SCORE_BASE)
            elif 0 < weight_gain < BULK_WEIGHT_GAIN_SWEET_MIN:
                # Some gain but below sweet spot — partial credit
                frac = weight_gain / BULK_WEIGHT_GAIN_SWEET_MIN
                score += BULK_WEIGHT_SCORE_BASE + frac * (WEIGHT_MAX_POINTS - BULK_WEIGHT_SCORE_BASE)
            elif weight_gain <= 0:
                # Lost weight while bulking — not fueling growth
                if weight_gain < -0.5:
                    score -= BULK_WEIGHT_LOSS_PENALTY
                # No penalty for staying flat (0 to -0.5)
        else:
            # Cut mode: original logic — reward weight loss
            if weight_delta >= WEIGHT_LOSS_FULL_THRESHOLD:
                score += WEIGHT_MAX_POINTS
            elif weight_delta >= 0:
                score += WEIGHT_SCORE_BASE + (weight_delta * WEIGHT_SCORE_MULTIPLIER)
            elif weight_delta < -WEIGHT_GAIN_PENALTY_THRESHOLD:
                score -= WEIGHT_GAIN_PENALTY

        score = max(SCORE_MIN, min(SCORE_MAX, score))
        return score, None, drivers

    except Exception as exc:
        return None, f"System Error: {exc}", None


def sync_plan_effectiveness_logs(
    force_resync: bool = False,
    goals: "dict | None" = None,
    fasting: "dict | None" = None,
    demo_mode: bool = False,
    mode: str = DEFAULT_MODE,
    pre_sh=None,
) -> None:
    """Backfill and update daily plan effectiveness scores in Google Sheets.

    Parameters
    ----------
    force_resync:
        If ``True``, overwrites existing entries for the extended backfill window.
    goals:
        Pre-fetched user goals dict (required).
    fasting:
        Pre-fetched fasting schedule dict (required).
    demo_mode:
        Skip the sync when running in demo mode.
    """
    if demo_mode:
        return

    if goals is None or fasting is None:
        log.warning(
            "sync_plan_effectiveness_logs: goals and fasting are required; skipping."
        )
        return

    try:
        sh = pre_sh if pre_sh is not None else open_sheet()

        try:
            log_ws = sh.worksheet(WS_PLAN_EFFECTIVENESS)
        except gspread.WorksheetNotFound:
            log_ws = sh.add_worksheet(
                title=WS_PLAN_EFFECTIVENESS, rows="100", cols="8"
            )
            log_ws.append_row(
                [
                    "Date",
                    "Calorie Pts",
                    "Protein Pts",
                    "Fast Timing Pts",
                    "Ad Score",
                    "Weight Shift",
                    "Plan Score",
                    "Mode",
                ]
            )

        data = log_ws.get_all_values()
        date_row_map = {row[0]: i + 1 for i, row in enumerate(data)}
        logged_dates = set(date_row_map.keys())

        now = datetime.now(EASTERN).date()
        backfill_range = (
            SCORE_FORCE_BACKFILL_DAYS if force_resync else SCORE_BACKFILL_DAYS
        )

        days_logged_this_run = 0
        for i in range(1, backfill_range + 1):
            target_date = now - timedelta(days=i)
            date_str = target_date.strftime("%Y-%m-%d")

            if date_str not in logged_dates or force_resync:
                score, msg, drivers = calculate_plan_effectiveness(
                    calc_date=target_date,
                    pre_sh=sh,
                    pre_goals=goals,
                    pre_fasting=fasting,
                    mode=mode,
                )

                if drivers:
                    daily_breakdown = drivers.get("daily_breakdown", {})
                    day_data = daily_breakdown.get(target_date, {})

                    cal_pts = day_data.get("cal_pts", 0.0)
                    prot_pts = day_data.get("prot_pts", 0.0)
                    time_pts = day_data.get("time_pts", 0.0)
                    day_score = day_data.get("day_score", 0.0)

                    day_ad_score = day_score / 2.0
                    weight_shift = drivers.get("weight_shift", 0.0)
                    final_score = score if score is not None else 0.0

                    row_content = [
                        date_str,
                        cal_pts,
                        prot_pts,
                        time_pts,
                        round(day_ad_score, 2),
                        round(weight_shift, 2),
                        round(final_score, 2),
                        mode,
                    ]

                    if date_str in date_row_map:
                        if force_resync:
                            log_ws.update(
                                f"A{date_row_map[date_str]}:H{date_row_map[date_str]}",
                                [row_content],
                            )
                    else:
                        log_ws.append_row(row_content)
                        time.sleep(SCORE_APPEND_SLEEP)

                    days_logged_this_run += 1
                    if days_logged_this_run >= SCORE_MAX_DAYS_PER_RUN:
                        break
                else:
                    log.warning("Skipped %s: %s", date_str, msg)

    except Exception as exc:
        log.exception("Sync error: %s\n%s", exc, traceback.format_exc())
