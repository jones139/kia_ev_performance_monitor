#!/usr/bin/env python3
"""Analyse collected Kia EV data and graph the estimated vehicle range.

Reads the CSV files written by collect.py (data/samples.csv and
data/daily.csv) plus, optionally, the charging sessions captured by
push_service.py (data/charging_sessions.csv), and produces:

  * a printed summary: latest spot estimates, rolling averages, planning
    ranges, period totals, an "implied battery capacity" diagnostic, and an
    energy-accounting check comparing the API's daily kWh with the battery
    energy implied by the battery-% drop (a ratio below 1 means the API
    under-reports consumption and method 2 reads high)
  * a PNG graph with six panels:

      Method 1 (battery % change vs distance driven):
          full range (km) = distance / pct_drop * 100
          Shows the daily spot estimate, a rolling average and a planning
          range, plus the method 2 rolling average as a faint comparison line.

      Method 2 (kWh used x battery capacity):
          full range (km) = distance / (kwh_used * correction) * capacity_kwh
          ``correction`` is [analysis].api_energy_correction ("auto" by
          default): the car's energy meter reports motor-side energy and
          omits drivetrain losses, so its kWh explain only ~79% of the
          battery energy implied by the % drop (see energy_accounting).
          Shows the daily spot estimate, rolling average and planning range,
          plus the method 1 rolling average as a faint comparison line.
          The method 1 and method 2 panels share a common y-axis range so
          they can be compared directly.

      Daily distance travelled:  the per-day distance from the API's daily
          stats, in the reporting units.

      Method 1 / Method 2 range ratio:  method 1 estimate divided by method
          2 estimate for each day where both exist, showing how the two
          methods' estimates vary relative to one another.

      Unit per percent battery change, over time:  for each driving leg
          (morning post-charge % -> evening pre-charge %), the distance
          driven divided by the % drop, in the reporting units; the same
          relationship as method 1's range estimate rescaled (full range
          = 100x this value).  Spot values plus a rolling average.

      Unit per percent battery change, over distance:  the same per-leg
          metric as a scatter plot, one point per driving leg: x is the
          distance driven in that leg (reporting units), y is the leg's
          unit per percent (e.g. 40 miles driven using 20% battery lands
          at (40, 2)), so long efficient journeys and short wasteful ones
          can be compared directly.

    Each method panel shows the daily spot estimate, a rolling average over
    the previous N days (default 7), and a "planning range" line: the rolling
    average scaled to the usable state-of-charge window, i.e. assuming the
    battery is only run from plan_max_pct down to plan_min_pct
    (default 100% -> 20%, a factor of 0.8).

Days are only used for an estimate when they pass sanity thresholds from
config.toml [analysis] (minimum distance, minimum % drop, minimum kWh),
which filters out noise from days with little or no driving, and from days
when the car was charged during the day.  For such days the charging
sessions captured by push_service.py are used to subtract the daytime
charging from the battery-% drop before applying the same thresholds, so
a day with a mid-day charge is only skipped when no session data is
available to correct it.

Command line interface:
    analyze.py [--config FILE] [--data-dir DIR] [--samples FILE]
               [--daily FILE] [--sessions FILE] [--output FILE.png]
               [--window DAYS] [--capacity-kwh KWH]
               [--units {km,miles}] [--show]
"""

from __future__ import annotations

import argparse
import csv
import logging
import statistics
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

import kia_common
from kia_common import logger

# Rolling-average / planning-line colours (shared by both panels).
COLOR_SPOT = "#9aa5b1"      # daily spot estimates (thin, grey-blue)
COLOR_ROLLING = "#1f77b4"   # rolling average (solid blue)
COLOR_PLANNING = "#e67e22"  # planning range (dashed orange)
COLOR_COMPARE = "#9ca3af"   # faint comparison line: the other method's result

# Seasonal colours for the per-leg efficiency scatter: red = summer
# (Jun/Jul/Aug), blue = winter (Dec/Jan/Feb), grey = every other month.
COLOR_SUMMER = "#d62728"
COLOR_WINTER = "#1f77b4"
SUMMER_MONTHS = {6, 7, 8}
WINTER_MONTHS = {12, 1, 2}

# A charge ending more than this long after the morning sample counts as a
# mid-day top-up.  Duplicate records of the SAME overnight charge (the
# collector and the spreadsheet import both anchor it) differ by minutes,
# so they must not be mistaken for a second charge.
MIDDAY_CHARGE_GAP = timedelta(hours=2)


@dataclass
class DayRecord:
    """All collected data for one calendar day, ready for range estimation.

    Fields: ``date`` (datetime.date); ``pct_start`` / ``pct_end`` are the
    battery % from the first post_charge and last pre_charge sample of that
    day (None when missing); ``pair_measured`` is True when both bounding
    samples are real anchors (source not "manual_derived"), i.e. the %
    drop was measured rather than apportioned from a charge period;
    ``charged_during_day`` is True when the car charged again between the
    morning and evening samples, which makes that day's % drop an
    understatement of consumption (the top-up refilled part of it);
    ``sessions_pct_added`` is the total SoC % gained from charging sessions
    overlapping this day's driving window (0.0 when no sessions file exists
    or no sessions overlap);
    ``distance_km`` / ``kwh_used`` are the API's per-day driving stats
    (None when the day is absent from daily.csv); ``distance_range_km``
    is the spreadsheet import's period-consistent distance share for the
    day (None when absent), used as method 1's distance basis so that
    apportioned % drops pair with matching distances; ``capacity_kwh`` is
    the usable battery capacity in effect that day (forward-filled from
    samples.csv, else the config value).
    """

    date: date
    pct_start: float | None = None
    pct_end: float | None = None
    pair_measured: bool = False
    charged_during_day: bool = False
    sessions_pct_added: float = 0.0
    distance_km: float | None = None
    distance_range_km: float | None = None
    kwh_used: float | None = None
    capacity_kwh: float | None = None


def _to_float(value) -> float | None:
    """Convert a CSV cell to float, returning None for empty/invalid data."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def load_samples(path: Path) -> list[dict]:
    """Load samples.csv into a list of parsed sample dicts.

    Interface: takes the Path to samples.csv (may not exist yet) and
    returns a list sorted by timestamp, each dict containing: ts
    (datetime), date (date), sample_type (str), battery_pct (float|None),
    capacity_kwh (float|None), vehicle_name (str) and source (str, the
    provenance tag written by collect.py / the spreadsheet import; ""
    when absent).  Malformed rows are skipped with a warning.
    """
    samples: list[dict] = []
    if not path.exists():
        return samples
    with open(path, "r", newline="", encoding="utf-8") as handle:
        for line_no, row in enumerate(csv.DictReader(handle), start=2):
            try:
                ts = datetime.fromisoformat(row["timestamp_local"])
                if ts.tzinfo is None:
                    # Rows written without an offset (e.g. the spreadsheet
                    # import's nominal local times) are read as local time.
                    ts = ts.astimezone()
                sample_date = date.fromisoformat(row["date_local"])
            except (KeyError, ValueError) as error:
                logger.warning("Skipping malformed row %d in %s (%s)",
                               line_no, path, error)
                continue
            samples.append({
                "ts": ts,
                "date": sample_date,
                "sample_type": row.get("sample_type", ""),
                "battery_pct": _to_float(row.get("battery_pct")),
                "capacity_kwh": _to_float(row.get("capacity_kwh_used")),
                "vehicle_name": row.get("vehicle_name", ""),
                "source": row.get("source", "") or "",
            })
    samples.sort(key=lambda sample: sample["ts"])
    return samples


def load_daily(path: Path) -> dict[date, dict]:
    """Load daily.csv into a dict keyed by calendar date.

    Interface: takes the Path to daily.csv (may not exist yet) and returns
    {date: {"distance_km": float|None, "kwh_used": float|None,
    "source": str, "distance_range_km": float|None}} where
    distance_range_km is the period-consistent distance share written by
    the spreadsheet import (None when absent).  Rows with an unparseable
    date are skipped with a warning.
    """
    daily: dict[date, dict] = {}
    if not path.exists():
        return daily
    with open(path, "r", newline="", encoding="utf-8") as handle:
        for line_no, row in enumerate(csv.DictReader(handle), start=2):
            try:
                day = date.fromisoformat(row["date"])
            except (KeyError, ValueError) as error:
                logger.warning("Skipping malformed row %d in %s (%s)",
                               line_no, path, error)
                continue
            daily[day] = {
                "distance_km": _to_float(row.get("distance_km")),
                "kwh_used": _to_float(row.get("kwh_used")),
                "source": row.get("source", "") or "api",
                "distance_range_km": _to_float(row.get("distance_range_km")),
            }
    return daily


def load_sessions(path: Path) -> list[dict]:
    """Load charging_sessions.csv into a list of session dicts.

    Interface: takes the Path to charging_sessions.csv (may not exist yet)
    and returns a list of parsed session dicts, each containing:
    start_utc (datetime), end_utc (datetime), soc_gain_pct (float),
    energy_kwh (float).  Only rows with status == "end" are included;
    malformed rows are skipped with a warning.
    """
    sessions: list[dict] = []
    if not path.exists():
        return sessions
    with open(path, "r", newline="", encoding="utf-8") as handle:
        for line_no, row in enumerate(csv.DictReader(handle), start=2):
            if row.get("status") != "end":
                continue
            try:
                start_utc = datetime.fromisoformat(row["start_utc"])
                end_utc = datetime.fromisoformat(row["end_utc"])
            except (KeyError, ValueError) as error:
                logger.warning("Skipping malformed session row %d in %s (%s)",
                               line_no, path, error)
                continue
            soc_gain = _to_float(row.get("soc_gain_pct"))
            energy_kwh = _to_float(row.get("energy_kwh"))
            if soc_gain is None or energy_kwh is None:
                logger.warning("Skipping malformed session row %d in %s "
                               "(missing or non-numeric gain)", line_no, path)
                continue
            if soc_gain <= 0 or energy_kwh <= 0:
                logger.debug("Skipping session row %d: non-positive gain",
                             line_no)
                continue
            sessions.append({
                "start_utc": start_utc,
                "end_utc": end_utc,
                "soc_gain_pct": soc_gain,
                "energy_kwh": energy_kwh,
            })
    return sessions


def _capacity_on(day: date, capacity_points: list[tuple[date, float]],
                 default: float) -> float:
    """Return the battery capacity in effect on a given date.

    Interface: takes the date, a sorted list of (sample_date, capacity_kwh)
    points taken from samples.csv, and a default capacity.  Returns the
    most recent recorded capacity at or before ``day``, or ``default`` when
    no sample is that old (forward fill).
    """
    value = default
    for point_date, capacity in capacity_points:
        if point_date <= day:
            value = capacity
        else:
            break
    return value


def build_day_records(
    samples: list[dict],
    daily: dict[date, dict],
    sessions: list[dict],
    config: dict,
    default_capacity: float,
) -> list[DayRecord]:
    """Combine samples, daily stats and sessions into one DayRecord per calendar day.

    Interface: takes the parsed samples (load_samples), parsed daily stats
    (load_daily), parsed charging sessions (load_sessions), the config dict
    and the fallback capacity in kWh.  Returns DayRecords sorted by date
    covering every date present in either data source.

    Pairing rules: ``pct_start`` is the battery % of the FIRST post_charge
    sample of the day (just after the overnight charge finished) and
    ``pct_end`` the battery % of the LAST pre_charge sample taken AFTER
    that morning sample (just before the next charge starts); the time
    rule keeps days with a mid-day en-route charge from pairing the
    post-charge level with the pre-charge level of the same charge.
    Sessions overlapping the day's driving window (morning post_charge
    timestamp → evening pre_charge timestamp) are summed into
    ``sessions_pct_added``; timestamps are normalized to local time before
    comparison.  Per-day capacity is forward-filled from the capacities
    recorded by collect.py, falling back to ``default_capacity``.
    """
    capacity_points = [
        (sample["date"], sample["capacity_kwh"])
        for sample in samples
        if sample["capacity_kwh"] is not None
    ]
    by_date: dict[date, list[dict]] = {}
    for sample in samples:
        by_date.setdefault(sample["date"], []).append(sample)

    records: list[DayRecord] = []
    for day in sorted(set(daily) | set(by_date)):
        day_samples = by_date.get(day, [])
        morning = [s for s in day_samples
                   if s["sample_type"] == "post_charge" and s["battery_pct"] is not None]
        pct_start = morning[0]["battery_pct"] if morning else None
        morning_ts = morning[0]["ts"] if morning else None
        evening = [s for s in day_samples
                   if s["sample_type"] == "pre_charge" and s["battery_pct"] is not None
                   and (morning_ts is None or s["ts"] > morning_ts)]
        stats = daily.get(day, {})
        pair_measured = bool(morning and evening) and all(
            s["source"] != "manual_derived" for s in (morning[0], evening[-1])
        )
        # A second charge ENDING well after the morning sample means the
        # car was topped up during the day: the morning/evening % pair no
        # longer measures that day's consumption.
        charged_during_day = bool(morning_ts) and any(
            sample["sample_type"] == "post_charge"
            and sample["ts"] - morning_ts > MIDDAY_CHARGE_GAP
            for sample in day_samples
        )

        # Find charging sessions overlapping the day's driving window
        # (morning post_charge timestamp -> evening pre_charge timestamp).
        sessions_pct_added = 0.0
        if charged_during_day and morning_ts and evening:
            evening_ts = evening[-1]["ts"]
            # Normalize session timestamps to local time for comparison.
            # Sessions that span midnight are handled by checking overlap
            # with the full day's window.
            for session in sessions:
                # Convert session UTC timestamps to local time
                session_start = session["start_utc"].astimezone()
                session_end = session["end_utc"].astimezone()
                # Check if session overlaps with [morning_ts, evening_ts]
                if session_start < evening_ts and session_end > morning_ts:
                    sessions_pct_added += session["soc_gain_pct"]

        records.append(DayRecord(
            date=day,
            pct_start=pct_start,
            pct_end=evening[-1]["battery_pct"] if evening else None,
            pair_measured=pair_measured,
            charged_during_day=charged_during_day,
            sessions_pct_added=sessions_pct_added,
            distance_km=stats.get("distance_km"),
            distance_range_km=stats.get("distance_range_km"),
            kwh_used=stats.get("kwh_used"),
            capacity_kwh=_capacity_on(day, capacity_points, default_capacity),
        ))
    return records


def estimate_series(
    records: list[DayRecord], config: dict, kwh_correction: float = 1.0
) -> tuple[dict[str, list[tuple[date, float]]], dict[str, int]]:
    """Compute the daily range estimates for both methods.

    Interface: takes the DayRecords (build_day_records), the config dict
    and ``kwh_correction``, the factor applied to the API's reported kWh
    before method 2 (1.0 = raw API values; see resolve_kwh_correction).
    Returns (series, skipped) where ``series`` maps names to sorted
    lists of (date, value):
        "range_pct"        - full-charge range (km) from battery-% change
        "range_kwh"        - full-charge range (km) from kWh used x capacity
        "implied_capacity" - kWh implied by kWh-used vs %-drop (diagnostic)
        "distance" / "kwh" - raw per-day distance (km) / energy (kWh)
    and ``skipped`` counts days rejected by each sanity rule, for the
    summary.  Thresholds come from config [analysis]: min_pct_delta,
    min_distance_km, min_kwh_used, capacity_check_min_pct_delta, plus a
    physical plausibility band (min_range_km / max_range_km) applied to
    the finished estimates: values outside it are discarded as glitches
    (typically days where the API's per-day distance attribution and the
    manual charging log's odometer deltas disagree about when km were
    driven).
    """
    analysis = config["analysis"]
    min_pct = float(analysis["min_pct_delta"])
    min_km = float(analysis["min_distance_km"])
    min_kwh = float(analysis["min_kwh_used"])
    min_pct_capacity = float(analysis["capacity_check_min_pct_delta"])
    band_lo = float(analysis["min_range_km"])
    band_hi = float(analysis["max_range_km"])

    series: dict[str, list[tuple[date, float]]] = {
        "range_pct": [], "range_kwh": [], "implied_capacity": [],
        "distance": [], "kwh": [],
    }
    skipped = {"charged_during_day": 0, "pct_delta_too_small": 0,
               "usage_too_small": 0, "missing_sample_pair": 0,
               "implausible_estimate": 0}

    for record in records:
        if record.distance_km is not None:
            series["distance"].append((record.date, record.distance_km))
        if record.kwh_used is not None:
            series["kwh"].append((record.date, record.kwh_used))

        pct_delta = None
        if record.pct_start is not None and record.pct_end is not None:
            pct_delta = record.pct_start - record.pct_end
            if record.charged_during_day:
                # A mid-day top-up refilled part of the drop, so the raw
                # %-delta understates consumption.  Add the session charge
                # back to the net SoC change to recover the true
                # consumption.  Without session data the uncorrected drop
                # is kept anyway; the sanity gates below (negative or too
                # small) reject the day when it is implausible.
                if record.sessions_pct_added > 0:
                    pct_delta += record.sessions_pct_added
        elif record.distance_km is not None:
            # A driving day with no morning/evening sample pair: the
            # %-based method cannot be applied.
            skipped["missing_sample_pair"] += 1

        distance_ok = (record.distance_km is not None
                       and record.distance_km >= min_km)
        # Method 1's distance basis: the period-consistent share when the
        # day came from the spreadsheet import (its % drop was apportioned
        # with the same weights), otherwise the API's per-day distance.
        km_pct = (record.distance_range_km
                  if record.distance_range_km is not None
                  else record.distance_km)
        distance_ok_pct = km_pct is not None and km_pct >= min_km

        # Method 1: battery-% change vs distance driven.
        accepted_pct = accepted_kwh = False
        if pct_delta is not None and distance_ok_pct:
            if pct_delta < 0:
                skipped["charged_during_day"] += 1
            elif pct_delta < min_pct:
                skipped["pct_delta_too_small"] += 1
            else:
                value = 100.0 * km_pct / pct_delta
                if band_lo <= value <= band_hi:
                    series["range_pct"].append((record.date, value))
                    accepted_pct = True
                else:
                    skipped["implausible_estimate"] += 1

        # Method 2: reported kWh used x battery capacity.  The API's kWh are
        # scaled by kwh_correction first (the car's energy meter omits
        # drivetrain losses; see resolve_kwh_correction).
        kwh = (record.kwh_used * kwh_correction
               if record.kwh_used is not None else None)
        if (distance_ok and kwh is not None and kwh >= min_kwh
                and record.capacity_kwh):
            value = record.capacity_kwh * record.distance_km / kwh
            if band_lo <= value <= band_hi:
                series["range_kwh"].append((record.date, value))
                accepted_kwh = True
            else:
                skipped["implausible_estimate"] += 1
        elif distance_ok and kwh is not None:
            skipped["usage_too_small"] += 1

        # Diagnostic: usable capacity implied by the day's own data, only
        # on days where both estimates passed every sanity check AND the
        # % drop was measured between two anchored samples (apportioned
        # drops do not align day-by-day with the API's kWh attribution).
        if (accepted_pct and accepted_kwh and record.pair_measured
                and pct_delta >= min_pct_capacity):
            series["implied_capacity"].append(
                (record.date, kwh / (pct_delta / 100.0))
            )

    return series, skipped


def energy_accounting(records: list[DayRecord]) -> dict:
    """Compare API-reported energy use with battery energy from the % drop.

    Interface: takes the DayRecords.  Over every day that has BOTH a
    positive battery-% drop and API kWh data, sums the battery energy
    implied by the drop (pct_delta / 100 x that day's capacity) and the
    energy the API reported.  Returns a dict with:
        "days"        - number of days included
        "soc_kwh"     - battery energy implied by the % drops (kWh)
        "api_kwh"     - energy reported by the API (kWh)
        "ratio"       - api_kwh / soc_kwh, or None when unavailable
        "gap_kwh"     - soc_kwh - api_kwh (unaccounted energy, kWh)
        "gap_per_day" - gap_kwh / days, or None when there are no days
        "distance_km" - distance driven over the included days (km)
        "gap_per_100km" - gap_kwh per 100 km, or None when no distance
    When the car charged during the day, the session's SoC gain is added
    back to the raw drop so the day still counts; days are excluded when
    the corrected drop is zero/negative, and when either quantity is
    missing.
    Individual days can be misleading when the % drop was apportioned
    across a charge period, but sums over consecutive days reproduce the
    measured period totals, so the aggregate ratio is meaningful.  A ratio
    below 1 means the API's daily stats under-report the energy that
    actually left the battery, which makes method 2's range estimate
    optimistic.  Comparing gap_per_day with gap_per_100km shows whether
    the missing energy is time-based (parked/standby) or distance-based
    (used while driving): measured data show a stable per-100 km gap and
    no per-day component, i.e. a metering shortfall proportional to
    traction energy (drivetrain losses), not a parked drain.
    """
    def corrected_drop(record: DayRecord) -> float | None:
        """Raw %-drop plus any session charge added back on charging days.

        Returns None when the record lacks a sample pair (so the day is
        excluded from the accounting).
        """
        if record.pct_start is None or record.pct_end is None:
            return None
        drop = record.pct_start - record.pct_end
        if record.charged_during_day and record.sessions_pct_added > 0:
            drop += record.sessions_pct_added
        return drop

    days = [
        record for record in records
        if (record.kwh_used is not None and record.capacity_kwh
            and corrected_drop(record) is not None
            and corrected_drop(record) > 0)
    ]
    soc_kwh = sum(corrected_drop(record) / 100.0 * record.capacity_kwh
                  for record in days)
    api_kwh = sum(record.kwh_used for record in days)
    distance_km = sum(record.distance_km or 0.0 for record in days)
    ratio = api_kwh / soc_kwh if soc_kwh > 0 else None
    gap = soc_kwh - api_kwh
    return {
        "days": len(days),
        "soc_kwh": soc_kwh,
        "api_kwh": api_kwh,
        "ratio": ratio,
        "gap_kwh": gap,
        "gap_per_day": gap / len(days) if days else None,
        "distance_km": distance_km,
        "gap_per_100km": gap / distance_km * 100.0 if distance_km else None,
    }


def resolve_kwh_correction(
    config: dict, records: list[DayRecord]
) -> tuple[float, str]:
    """Resolve the factor applied to the API's kWh inside method 2.

    Interface: takes the config dict and the DayRecords.  Returns
    (factor, note) where ``factor`` is >= 1.0 and ``note`` is a short
    human-readable explanation for the summary/page.

    [analysis].api_energy_correction may be "auto" (default) or a number.
    "auto" derives the factor from energy_accounting(): the API's daily
    kWh are consistently a fraction of the battery energy implied by the
    % drop because the car meters motor-side energy and omits drivetrain
    losses, so factor = 1 / ratio.  It needs at least 10 qualifying days
    and a plausible ratio (0.5-0.98); otherwise 1.0 is used and the note
    says so.  A configured number is used as-is (clamped to 1.0-2.0).
    The factor never shrinks range: values below 1.0 are clamped to 1.0.
    """
    setting = config["analysis"].get("api_energy_correction", "auto")
    if isinstance(setting, str):
        text = setting.strip().lower()
        if text in ("", "auto"):
            energy = energy_accounting(records)
            ratio = energy["ratio"]
            if energy["days"] >= 10 and ratio and 0.5 <= ratio < 0.98:
                return min(1.0 / ratio, 2.0), (
                    f"auto: API reports {ratio:.0%} of battery energy over "
                    f"{energy['days']} day(s)"
                )
            return 1.0, (
                f"auto: only {energy['days']} usable day(s); using 1.00"
            )
        try:
            setting = float(text)
        except ValueError:
            logger.warning(
                "Invalid [analysis].api_energy_correction %r; using 1.0",
                text,
            )
            return 1.0, "invalid setting; using 1.00"
    try:
        factor = float(setting)
    except (TypeError, ValueError):
        logger.warning(
            "Invalid [analysis].api_energy_correction %r; using 1.0", setting
        )
        return 1.0, "invalid setting; using 1.00"
    clamped = min(max(factor, 1.0), 2.0)
    if clamped != factor:
        logger.warning(
            "api_energy_correction %.2f clamped to %.2f", factor, clamped
        )
    return clamped, "configured in config.toml"


def build_efficiency_series(
    records: list[DayRecord], config: dict, unit_factor: float = 1.0
) -> tuple[
    list[tuple[date, float]],
    list[tuple[float, float, int]],
    dict[str, int],
]:
    """Compute "unit per percent battery change" for each driving leg.

    The metric answers "how many unit (miles or km) do I get per percent
    of battery I use?", which is method 1's range estimate rescaled:
    ``unit_per_pct = unit_driven / pct_drop`` (the full-pack range in the
    reporting unit is simply 100x this).

    Each DayRecord's ``pct_start``/``pct_end`` pair (first post_charge →
    last pre_charge sample of the day, see build_day_records) IS the
    driving leg, so legs are derived from the DayRecords directly and
    ``distance_km`` is taken from the API's daily figures.  The same
    sanity gates as estimate_series apply ([analysis].min_pct_delta,
    .min_distance_km, and the min_range_km/max_range_km plausibility
    band); the band is rescaled by ``unit_factor`` (the km→reporting-unit
    factor from output_units) because the metric is expressed in the
    reporting unit while the band is stored in km.

    Returns ``(series, distance_series, skipped)`` where ``series`` holds
    ``(leg_date, unit_per_pct)`` (the leg's calendar day),
    ``distance_series`` one scatter point per driving leg,
    ``(leg_distance, unit_per_pct, month)``, for the "versus distance"
    graph: x is the distance driven in that leg in reporting units, y the
    leg's unit per percent, and month the leg's calendar month (used to
    colour-code the scatter by season), and
    ``skipped`` counts rejected legs by reason: missing_sample_pair
    (no % pair, or corrected drop non-positive), pct_delta_too_small,
    usage_too_small (distance below min_distance_km), implausible_estimate
    (outside the band).
    """
    analysis = config.get("analysis", {})
    min_pct_delta = float(analysis.get("min_pct_delta", 2.0))
    min_distance_km = float(analysis.get("min_distance_km", 1.0))
    band_lo = float(analysis.get("min_range_km", 150.0)) * unit_factor / 100.0
    band_hi = float(analysis.get("max_range_km", 500.0)) * unit_factor / 100.0

    skipped = {
        "missing_sample_pair": 0,
        "pct_delta_too_small": 0,
        "usage_too_small": 0,
        "implausible_estimate": 0,
    }

    series: list[tuple[date, float]] = []
    distance_series: list[tuple[float, float, int]] = []
    for record in records:
        if record.pct_start is None or record.pct_end is None:
            skipped["missing_sample_pair"] += 1
            continue
        if record.distance_km is None:
            skipped["missing_sample_pair"] += 1
            continue

        pct_drop = record.pct_start - record.pct_end
        if record.charged_during_day and record.sessions_pct_added > 0:
            # A mid-day top-up refilled part of the drop, so the raw
            # %-delta understates consumption; add the session charge back
            # to recover the true drop.
            pct_drop += record.sessions_pct_added
        if pct_drop <= 0:
            # Battery rose between post and pre charge: not a driving leg.
            skipped["missing_sample_pair"] += 1
            continue
        if pct_drop < min_pct_delta:
            skipped["pct_delta_too_small"] += 1
            continue
        if record.distance_km < min_distance_km:
            skipped["usage_too_small"] += 1
            continue

        value = record.distance_km * unit_factor / pct_drop
        if not band_lo <= value <= band_hi:
            skipped["implausible_estimate"] += 1
            continue

        series.append((record.date, value))
        # x in reporting units too, so both axes match when units are miles.
        # The month rides along so the graph can colour points by season.
        distance_series.append(
            (record.distance_km * unit_factor, value, record.date.month)
        )

    return series, distance_series, skipped


def eff_season_lines(points: list[tuple[float, float, int]]):
    """Split per-leg scatter points by season into line tuples.

    Each point carries the leg's month; red = summer (Jun/Jul/Aug),
    blue = winter (Dec/Jan/Feb), grey = every other month.  A season
    with no legs produces no line, so the legend only lists seasons
    that actually have data.
    """
    seasons = (
        ("Summer (Jun-Aug)", COLOR_SUMMER, SUMMER_MONTHS),
        ("Winter (Dec-Feb)", COLOR_WINTER, WINTER_MONTHS),
        ("Other months", COLOR_SPOT, None),
    )
    lines: list[tuple[str, list, list, dict]] = []
    for label, color, months in seasons:
        if months is None:
            # Grey bucket: everything that is neither summer nor winter.
            selected = [
                (x, v) for x, v, m in points
                if m not in SUMMER_MONTHS and m not in WINTER_MONTHS
            ]
        else:
            selected = [
                (x, v) for x, v, m in points if m in months
            ]
        if selected:
            lines.append((
                label,
                [x for x, _ in selected], [v for _, v in selected],
                {"color": color, "marker": "o", "markersize": 6,
                 "linewidth": 0, "alpha": 0.8},
            ))
    return lines


def rolling_average(
    series: list[tuple[date, float]], window_days: int,
    weight_map: dict[date, float] | None = None,
) -> list[tuple[date, float]]:
    """Compute a rolling mean of a dated value series.

    Interface: takes a sorted list of (date, value) and the window size in
    calendar days.  Returns a sorted list of (date, mean) for EVERY
    calendar date between the first and last input date where the window
    [date - window_days + 1, date] contains at least one value, so the
    plotted line stays continuous across days without estimates.

    This computes a *time-based* rolling average: each point's value is the
    mean of all estimates in the [date - window_days + 1, date] window,
    regardless of how many estimates that includes or how they're spaced.
    Days with no estimates do not affect the calculation; the line stays
    continuous as long as there is at least one estimate within the window.
    This handles sparse data (multiple-day gaps) naturally: the rolling
    average includes whatever estimates are available and smooths across
    missing days.

    If *weight_map* is provided, each value is weighted by the corresponding
    weight (e.g. daily driving distance).  The weighted mean is
    ``sum(value * weight) / sum(weight)`` for all values in the window.
    Weights are looked up from *weight_map* by date; missing dates default
    to a weight of 1.0 (simple unweighted mean).
    """
    if not series:
        return []
    first, last = series[0][0], series[-1][0]
    span = timedelta(days=window_days - 1)
    result: list[tuple[date, float]] = []
    day = first
    while day <= last:
        # Collect (date, value) pairs in the window; extract just the values
        # for the unweighted mean, but keep pairs for weighted computation.
        window_pairs: list[tuple[date, float]] = [
            (value_date, value) for value_date, value in series
            if day - span <= value_date <= day
        ]
        if window_pairs:
            window_values = [v for _, v in window_pairs]
            if weight_map:
                weighted_sum = 0.0
                weight_total = 0.0
                for value_date, value in window_pairs:
                    weight = weight_map.get(value_date, 1.0)
                    weighted_sum += value * weight
                    weight_total += weight
                if weight_total > 0:
                    result.append((day, weighted_sum / weight_total))
                else:
                    result.append((day, sum(window_values) / len(window_values)))
            else:
                result.append((day, sum(window_values) / len(window_values)))
        day += timedelta(days=1)
    return result


def scale_series(
    series: list[tuple[date, float]], factor: float
) -> list[tuple[date, float]]:
    """Multiply every value in a dated series by a constant factor.

    Interface: takes a sorted list of (date, value) and the factor;
    returns a new list of (date, value * factor).  Used to derive the
    planning-range line from the rolling average.
    """
    return [(day, value * factor) for day, value in series]


def output_units(config: dict, override: str | None = None) -> tuple[str, float]:
    """Resolve the reporting units for the summary and graph.

    Interface: takes the config dict and an optional CLI override string;
    returns (unit_label, km_to_unit_factor) where unit_label is "km" or
    "mi" and the factor converts internally-stored km values into the
    reporting unit ("miles"/"mi" -> 1/1.609344).  Unknown values log a
    warning and fall back to km.  All stored data, sanity thresholds and
    the plausibility band remain km regardless of this setting.
    """
    raw = str(override or config["analysis"].get("output_units", "km"))
    raw = raw.strip().lower()
    if raw in ("miles", "mile", "mi"):
        return "mi", 1.0 / kia_common.MILES_TO_KM
    if raw not in ("km", "kilometres", "kilometers"):
        logger.warning("Unknown output units %r; reporting in km", raw)
    return "km", 1.0


def make_graph(
    output_path: Path,
    panels: list[dict],
    vehicle_name: str,
    show: bool = False,
    unit_label: str = "km",
    share_y_groups: list[list[int]] | None = None,
    x_axis_panel: int | None = None,
) -> None:
    """Render the range graph (one panel per metric) and save it as a PNG.

    Interface: takes the output Path, a list of panels where each panel is a
    dict with ``title`` (subplot title), ``ylabel`` (y-axis label; defaults to
    "Estimated range (unit)") and ``lines`` (a list of
    ``(label, xs, ys, style_kwargs)`` tuples, where ``xs``/``ys`` are parallel
    lists of dates and values), the vehicle name (figure title), ``show`` to
    also display the figure interactively (requires a desktop session),
    ``unit_label`` ("km"/"mi") for the default y-axis label (series values must
    already be in that unit), ``share_y_groups`` (a list of panel-index
    groups that are given a common y-axis range, so the two method panels can
    be compared directly) and ``x_axis_panel``: index of the one panel whose
    x-axis is per-leg distance driven (numeric) rather than dates; the
    other panels stay on dates and the figure is not sharex.  Uses the
    non-interactive Agg backend unless ``show`` is set, so it is safe to run
    headless on a server.
    """
    import matplotlib

    if not show:
        matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    n = len(panels)
    sharex = x_axis_panel is None
    fig, axes = plt.subplots(
        n, 1, figsize=(12, 2.9 * n + 1.0),
        sharex=sharex, constrained_layout=True,
    )
    if n == 1:
        axes = [axes]

    # Give the nominated panel groups a common y-axis range so they can be
    # compared directly (used for the two method panels).
    for group in (share_y_groups or []):
        values = [
            value
            for idx in group
            for (_label, _xs, ys, _kw) in panels[idx]["lines"]
            for value in ys
        ]
        if values:
            lo, hi = min(values), max(values)
            pad = (hi - lo) * 0.05 if hi > lo else max(abs(hi) * 0.05, 1.0)
            for idx in group:
                axes[idx].set_ylim(lo - pad, hi + pad)

    for ax, panel in zip(axes, panels):
        has_data = False
        for label, xs, ys, kw in panel["lines"]:
            if xs and ys:
                ax.plot(xs, ys, label=label, **kw)
                has_data = True
        ax.set_title(panel["title"], fontsize=11)
        ax.set_ylabel(
            panel.get("ylabel") or f"Estimated range ({unit_label})"
        )
        if has_data:
            ax.legend(loc="best", fontsize=8)
        else:
            # Panel with no estimates yet: annotate instead of an empty axis.
            ax.text(0.5, 0.5, "No usable estimates yet",
                    transform=ax.transAxes, ha="center", va="center",
                    fontsize=11, color="#666666")
            ax.set_yticks([])
        ax.grid(True, alpha=0.3)
    # Label the x-axes.  With a dedicated distance panel the figure is not
    # sharex, so the date panels hide their tick labels (kept for reference
    # but not repeated) and only the distance panel shows numeric ticks.
    if sharex:
        axes[-1].set_xlabel("Date")
        fig.autofmt_xdate()
    else:
        for idx, ax in enumerate(axes):
            if idx != x_axis_panel:
                ax.tick_params(labelbottom=False)
        date_axes = [ax for idx, ax in enumerate(axes) if idx != x_axis_panel]
        for ax in date_axes:
            ax.figure.autofmt_xdate()
        axes[x_axis_panel].set_xlabel(f"Distance driven per leg ({unit_label})")
    fig.suptitle(
        f"{vehicle_name}: range and efficiency on a full charge "
        f"(100%\u21920%)",
        fontsize=13,
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(output_path, dpi=150)
    logger.info("Graph saved to %s", output_path)
    if show:
        plt.show()
    plt.close(fig)


def print_summary(
    records: list[DayRecord],
    series: dict[str, list[tuple[date, float]]],
    skipped: dict[str, int],
    rolling_pct: list[tuple[date, float]],
    rolling_kwh: list[tuple[date, float]],
    window_days: int,
    plan_factor: float,
    unit_label: str = "km",
    unit_factor: float = 1.0,
    kwh_correction: float = 1.0,
    correction_note: str = "",
    eff_skipped: dict[str, int] | None = None,
) -> None:
    """Print a text summary of the range analysis to stdout.

    Interface: takes the day records, the estimate series (estimate_series),
    the skipped-day counters, the two rolling-average series, the planning
    factor and the reporting units (``unit_label`` plus ``unit_factor``
    converting the internally-stored km values).  ``kwh_correction`` and
    ``correction_note`` describe the factor already applied to method 2's
    kWh (resolve_kwh_correction).  Range series passed in must already be
    in the reporting unit; distances taken from records are converted
    here.  ``eff_skipped`` optionally carries the per-leg counters from
    build_efficiency_series; it is reported on its own line because its
    keys overlap with the range-estimate reasons.  Prints: data period,
    the method-2 correction, per-method latest spot value / rolling
    average / planning range, period and recent-window totals, average
    efficiency, the implied-capacity diagnostic and rejected-day counts.
    Returns None.
    """
    driving_days = [r for r in records if r.distance_km is not None]
    line = "-" * 62
    print(line)
    print("Kia EV range analysis")
    print(line)
    if driving_days:
        print(f"Period: {driving_days[0].date} to {driving_days[-1].date} "
              f"({len(driving_days)} day(s) with API driving stats)")

    def describe(name: str,
                 spot: list[tuple[date, float]],
                 rolling: list[tuple[date, float]]) -> None:
        """Print latest spot / rolling / planning values for one method."""
        if not spot:
            print(f"{name}: no usable daily estimates yet")
            return
        spot_date, spot_value = spot[-1]
        print(f"{name}:")
        print(f"  latest daily estimate : {spot_value:7.0f} {unit_label}"
              f"  ({spot_date})")
        if rolling:
            roll_value = rolling[-1][0], rolling[-1][1]
            print(f"  {window_days}-day rolling avg : {roll_value[1]:7.0f} "
                  f"{unit_label}  ({roll_value[0]})")
            print(f"  planning range        : {roll_value[1] * plan_factor:7.0f} "
                  f"{unit_label}  (rolling avg x {plan_factor:.2f})")

    correction = f"x{kwh_correction:.2f}"
    if correction_note:
        correction += f" ({correction_note})"
    print(f"Method 2 energy correction: {correction}")
    describe("Method 1 (battery % change)", series["range_pct"], rolling_pct)
    describe("Method 2 (kWh used x capacity)", series["range_kwh"], rolling_kwh)

    # Period and recent-window totals.  Efficiency is computed only over
    # days that have BOTH distance and kWh (manual_derived rows carry
    # distance only), so the distance/kWh figures stay meaningful.
    both_days = [r for r in driving_days if r.kwh_used is not None]
    total_dist = sum(r.distance_km for r in driving_days) * unit_factor
    total_kwh = sum(r.kwh_used or 0.0 for r in driving_days)
    if both_days:
        eff_dist = sum(r.distance_km for r in both_days) * unit_factor
        eff_kwh = sum(r.kwh_used for r in both_days)
        print(f"Total: {total_dist:.0f} {unit_label} over "
              f"{len(driving_days)} day(s); "
              f"{eff_kwh:.1f} kWh over the {len(both_days)} day(s) with "
              f"energy data -> average {eff_dist / eff_kwh:.2f} "
              f"{unit_label}/kWh")
    cutoff = max((r.date for r in driving_days), default=None)
    if cutoff:
        recent = [r for r in both_days
                  if r.date > cutoff - timedelta(days=window_days)]
        recent_dist = sum(r.distance_km for r in recent) * unit_factor
        recent_kwh = sum(r.kwh_used or 0.0 for r in recent)
        if recent_kwh > 0:
            print(f"Last {window_days} days: {recent_dist:.0f} {unit_label} "
                  f"using {recent_kwh:.1f} kWh -> "
                  f"{recent_dist / recent_kwh:.2f} {unit_label}/kWh")

    # Implied battery capacity diagnostic.
    implied = [value for _, value in series["implied_capacity"]]
    if len(implied) >= 3:
        print(f"Implied usable battery capacity: median "
              f"{statistics.median(implied):.1f} kWh from {len(implied)} day(s) "
              f"(min {min(implied):.1f}, max {max(implied):.1f}) - compare "
              f"with [battery].capacity_kwh in config.toml")

    # Energy accounting: does the API's daily kWh explain the battery's
    # actual depletion?  A ratio below 1 means method 2 reads high.
    energy = energy_accounting(records)
    if energy["days"] >= 3 and energy["ratio"] is not None:
        print(f"Energy accounting: over {energy['days']} day(s) with both "
              f"battery-% and kWh data, the battery used "
              f"{energy['soc_kwh']:.1f} kWh but the API reported "
              f"{energy['api_kwh']:.1f} kWh ({energy['ratio']:.0%}); "
              f"{energy['gap_kwh']:.1f} kWh unaccounted "
              f"({energy['gap_per_day']:.1f} kWh/day, "
              f"{energy['gap_per_100km']:.1f} kWh/100km) -> raw method 2 "
              f"over-reads by ~{1 / energy['ratio'] - 1:.0%}")

    rejected = {reason: count for reason, count in skipped.items() if count}
    if rejected:
        print("Days excluded: " + ", ".join(
            f"{count} ({reason.replace('_', ' ')})"
            for reason, count in rejected.items()
        ))
    if eff_skipped:
        rejected_legs = {r: c for r, c in eff_skipped.items() if c}
        if rejected_legs:
            print("Legs excluded (unit per percent): " + ", ".join(
                f"{count} ({reason.replace('_', ' ')})"
                for reason, count in rejected_legs.items()
            ))
    print(line)


def main(argv: list[str] | None = None) -> int:
    """Entry point: load collected data, analyse it and write the graph.

    Interface: takes optional argv (defaults to sys.argv[1:]); supports
    --config, --data-dir, --samples, --daily, --sessions, --output,
    --window, --capacity-kwh and --show (see module docstring).  Returns 0
    on success, 1 when there is no data or not enough data to estimate range.
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", help="path to config.toml")
    parser.add_argument("--data-dir", help="override the data directory")
    parser.add_argument("--samples", help="override the samples CSV path")
    parser.add_argument("--daily", help="override the daily stats CSV path")
    parser.add_argument("--sessions",
                        help="override the charging sessions CSV path")
    parser.add_argument("--output", help="override the output PNG path")
    parser.add_argument("--window", type=int,
                        help="rolling-average window in days (default: config)")
    parser.add_argument("--capacity-kwh", type=float,
                        help="override the battery capacity used by method 2")
    parser.add_argument("--units", choices=("km", "miles"),
                        help="override [analysis].output_units for this run")
    parser.add_argument("--show", action="store_true",
                        help="also display the graph (needs a desktop session)")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )

    config = kia_common.load_config(args.config)
    paths = kia_common.paths_from_config(config)
    samples_path = Path(args.samples) if args.samples else paths["samples"]
    daily_path = Path(args.daily) if args.daily else paths["daily"]
    # Default matches push_service.py: charging_sessions.csv in the data dir.
    sessions_path = Path(args.sessions) if args.sessions else (
        paths["data_dir"] / "charging_sessions.csv")
    graph_path = Path(args.output) if args.output else paths["graph"]
    if args.data_dir and not (args.samples or args.daily):
        samples_path = Path(args.data_dir) / samples_path.name
        daily_path = Path(args.data_dir) / daily_path.name
    if args.data_dir and not args.sessions:
        sessions_path = Path(args.data_dir) / sessions_path.name
    if args.data_dir and not args.output:
        graph_path = Path(args.data_dir) / graph_path.name

    samples = load_samples(samples_path)
    daily = load_daily(daily_path)
    sessions = load_sessions(sessions_path)
    if not samples and not daily:
        logger.error(
            "No data found (%s and %s missing or empty). Run collect.py first.",
            samples_path, daily_path,
        )
        return 1

    # Capacity used when samples.csv has none recorded: CLI override, else
    # the config value (offline analysis cannot query the API).
    default_capacity, capacity_source, capacity_desc = (
        kia_common.resolve_battery_capacity_kwh(None, config)
    )
    if args.capacity_kwh is not None:
        default_capacity, capacity_source = args.capacity_kwh, "cli"
        capacity_desc = f"--capacity-kwh override {args.capacity_kwh:g} kWh"
    window_days = args.window or int(config["analysis"]["rolling_window_days"])
    plan_factor = ((float(config["analysis"]["plan_max_pct"])
                    - float(config["analysis"]["plan_min_pct"])) / 100.0)

    records = build_day_records(samples, daily, sessions, config, default_capacity)
    if args.capacity_kwh is not None:
        # A CLI capacity override applies to EVERY day (including days with
        # a capacity recorded by collect.py), so "what-if" experiments
        # rescale the whole history rather than only sample-less days.
        for record in records:
            record.capacity_kwh = args.capacity_kwh
    kwh_correction, correction_note = resolve_kwh_correction(config, records)
    series, skipped = estimate_series(records, config, kwh_correction)
    if not series["range_pct"] and not series["range_kwh"]:
        logger.error(
            "Not enough data yet to estimate range. Method 1 needs morning "
            "and evening samples on days with driving; method 2 needs "
            "daily distance/kWh stats. Keep running collect.py twice daily."
        )
        return 1

    # Build a weight map: date -> daily driving distance (km).
    # Days with more driving km get more influence on the rolling average.
    weight_map: dict[date, float] = {}
    for d, dist in series["distance"]:
        weight_map[d] = dist

    rolling_pct = rolling_average(series["range_pct"], window_days, weight_map)
    rolling_kwh = rolling_average(series["range_kwh"], window_days, weight_map)
    planning_pct = scale_series(rolling_pct, plan_factor)
    planning_kwh = scale_series(rolling_kwh, plan_factor)

    # Convert the finished range estimates (and everything derived from
    # them) from the internal km representation into the reporting units.
    unit_label, unit_factor = output_units(config, args.units)
    if unit_factor != 1.0:
        series["range_pct"] = scale_series(series["range_pct"], unit_factor)
        series["range_kwh"] = scale_series(series["range_kwh"], unit_factor)
        rolling_pct = scale_series(rolling_pct, unit_factor)
        rolling_kwh = scale_series(rolling_kwh, unit_factor)
        planning_pct = scale_series(planning_pct, unit_factor)
        planning_kwh = scale_series(planning_kwh, unit_factor)
    # Distance is stored in km; convert it to the reporting units too.
    series["distance"] = scale_series(series["distance"], unit_factor)

    # "Miles per percent battery change" per driving leg: the same
    # relationship as method 1's range estimate rescaled to the reporting
    # unit (full-pack range = 100x this).  build_efficiency_series applies
    # the unit_factor itself, so the result is NOT rescaled again below.
    eff_series, eff_distance_series, eff_skipped = build_efficiency_series(
        records, config, unit_factor
    )
    eff_rolling = rolling_average(eff_series, window_days)
    eff_unit_title = "Miles" if unit_label == "mi" else "km"

    # Ratio of method 1 to method 2 range, per day where both exist.
    pct_by_date = dict(series["range_pct"])
    kwh_by_date = dict(series["range_kwh"])
    ratio_series = [
        (day, pct_by_date[day] / kwh_by_date[day])
        for day in sorted(set(pct_by_date) & set(kwh_by_date))
        if kwh_by_date[day]
    ]

    vehicle_name = next(
        (s["vehicle_name"] for s in samples if s["vehicle_name"]), "Kia EV"
    )
    method2_title = (
        "Method 2: reported kWh used x battery capacity "
        f"(default: {capacity_desc}"
        + (f", API kWh x{kwh_correction:.2f}" if kwh_correction != 1.0 else "") + ")"
    )
    plan_max_pct = float(config["analysis"]["plan_max_pct"])
    plan_min_pct = float(config["analysis"]["plan_min_pct"])
    planning_label = (
        f"Planning range ({plan_max_pct:g}%\u2192{plan_min_pct:g}%)"
    )

    def panel_lines(spot, rolling, planning, compare, compare_label):
        """Build the (label, xs, ys, kwargs) line list for a method panel."""
        lines: list[tuple[str, list, list, dict]] = []
        if spot:
            lines.append((
                "Daily estimate",
                [d for d, _ in spot], [v for _, v in spot],
                {"color": COLOR_SPOT, "marker": ".", "markersize": 5,
                 "linewidth": 0.8},
            ))
        if rolling:
            lines.append((
                f"{window_days}-day rolling average",
                [d for d, _ in rolling], [v for _, v in rolling],
                {"color": COLOR_ROLLING, "linewidth": 2.2},
            ))
        if planning:
            lines.append((
                planning_label,
                [d for d, _ in planning], [v for _, v in planning],
                {"color": COLOR_PLANNING, "linewidth": 2.2,
                 "linestyle": "--"},
            ))
        if compare:
            lines.append((
                compare_label,
                [d for d, _ in compare], [v for _, v in compare],
                {"color": COLOR_COMPARE, "linewidth": 1.4, "linestyle": ":",
                 "alpha": 0.4},
            ))
        return lines

    panels = [
        {
            "title": "Method 1: battery % change vs distance driven",
            "ylabel": f"Estimated range ({unit_label})",
            "lines": panel_lines(
                series["range_pct"], rolling_pct, planning_pct,
                rolling_kwh, "Method 2 rolling avg (comparison)",
            ),
        },
        {
            "title": method2_title,
            "ylabel": f"Estimated range ({unit_label})",
            "lines": panel_lines(
                series["range_kwh"], rolling_kwh, planning_kwh,
                rolling_pct, "Method 1 rolling avg (comparison)",
            ),
        },
        {
            "title": "Daily distance travelled",
            "ylabel": f"Distance ({unit_label}/day)",
            "lines": [
                (
                    "Daily distance",
                    [d for d, _ in series["distance"]],
                    [v for _, v in series["distance"]],
                    {"color": COLOR_ROLLING, "marker": ".", "markersize": 4,
                     "linewidth": 1.0, "alpha": 0.85},
                )
            ],
        },
        {
            "title": "Method 1 / Method 2 range ratio",
            "ylabel": "Ratio (M1 \u00f7 M2)",
            "lines": [
                (
                    "M1 / M2 ratio",
                    [d for d, _ in ratio_series],
                    [v for _, v in ratio_series],
                    {"color": "#2ecc71", "marker": ".", "markersize": 4,
                     "linewidth": 1.2},
                )
            ],
        },
        {
            "title": f"{eff_unit_title} per percent battery change (vs time)",
            "ylabel": f"{unit_label} per 1% battery",
            "lines": panel_lines(eff_series, eff_rolling, None, None, ""),
        },
        {
            "title": f"{eff_unit_title} per percent battery change (per driving leg)",
            "ylabel": f"{unit_label} per 1% battery",
            "lines": eff_season_lines(eff_distance_series),
        },
    ]
    make_graph(
        graph_path,
        panels,
        vehicle_name=vehicle_name,
        show=args.show,
        unit_label=unit_label,
        share_y_groups=[[0, 1]],
        x_axis_panel=5,
    )
    print_summary(records, series, skipped, rolling_pct, rolling_kwh,
                  window_days, plan_factor, unit_label, unit_factor,
                  kwh_correction, correction_note, eff_skipped=eff_skipped)
    return 0


if __name__ == "__main__":
    sys.exit(main())
