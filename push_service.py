#!/usr/bin/env python3
"""Continuously capture charging events from Kia's MQTT push stream.

WHY THIS EXISTS
    collect.py runs twice a day and assumes the car sits still overnight.
    When the car is DRIVEN and CHARGED AWAY FROM HOME between the two runs
    the overnight charge is invisible to the time-based samples.  The Kia
    Connect EU/CCI (region 9) hub pushes vehicle status over MQTT the
    moment it changes, so a long-running listener here can see charging
    start/end events as they happen, wherever they happen.

WHAT IT DOES
    * Connects to the Kia API the same way collect.py does (cached token,
      automatic re-login) but forces region 9 (Europe/CCI) at RUNTIME -
      credentials.json (region 1) is never modified.  Push is only
      available on the CCI implementation, hence the override.
    * Subscribes the vehicle's push topics via the hyundai_kia_connect_api
      library (start_push).  Every CarStatus.Status delivery carries the
      full VSS payload; the library's EU parser discards all field detail,
      so this script installs the SAME raw-delivery capture hook used by
      push_capture.py (install_capture_hook wraps the region API's
      parse_push_message on the instance - the installed library is never
      touched) and does its own field mapping against the live-captured
      EU PV5 VSS shape.
    * Extracts the charging indicators from state.Vehicle.Green.*:
          ChargingInformation.Charging.SoC.Raw          -> battery SoC %
          Electric.SmartGrid.RealTimePower              -> charging power kW
          ChargingInformation.ConnectorFastening.State  -> plug state
          ChargingConnector.LockState                   -> connector lock
          BatteryManagement.BatteryRemain.Ratio         -> remaining %
    * Detects charging SESSIONS (power above a small threshold, or a
      rising SoC) and writes one row per session to
      data/charging_sessions.csv: a start row is appended when charging
      begins, then the matching row is overwritten in place with the
      completed session (duration, energy added, SoC gain) when it
      stops, so each session is a single row.  The raw stream also goes
      to data/push_events.jsonl via the capture hook (same format as
      push_capture.py) so nothing is ever lost before the mapping is
      finalised.
    * Keeps a REST fallback alive: every POLL_INTERVAL_MINUTES it calls
      update_vehicle_with_cached_state() (a light cached-state refresh,
      no force-refresh storm) and on each push disconnection it refreshes
      via the same path collect.py uses.  This also keeps the cached
      Vehicle attributes (odometer, battery %) fresh enough for the
      session rows.
    * Tolerates broker replay bursts: after a reconnect the CCI broker
      replays its backlog (~60 min of stale deliveries in testing).  A
      delivery whose latestUpdateTime is older than the newest one seen
      is logged and skipped; identical consecutive deliveries are
      deduplicated.

USAGE
    # Foreground, stop with Ctrl-C:
    ./venv/bin/python push_service.py

    # Long-running (survives logout), systemd unit example in README:
    nohup ./venv/bin/python push_service.py >> data/push_service.log 2>&1 &

    # Diagnostics only:
    ./venv/bin/python push_service.py --duration 300   # run 5 min, exit
    ./venv/bin/python push_service.py --no-fallback   # pure push, no REST
"""

from __future__ import annotations

import argparse
import csv
import logging
import signal
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import kia_common
from kia_common import logger

# Reuse the verified pieces: connect/refresh flow from collect.py, raw
# delivery capture hook from push_capture.py.  Importing a module only
# runs its definitions (both are __main__-guarded), so this is safe.
from collect import connect_and_refresh
from push_capture import DeliveryCapture, install_capture_hook

# ---------------------------------------------------------------------------
# Tuning constants (documented defaults; see README)
# ---------------------------------------------------------------------------

# Region override for push: 9 = REGION_EUROPE_CCI (KiaCciApiEU), the only
# EU implementation that supports MQTT push.  Applied to a COPY of the
# credentials dict at runtime; credentials.json is never rewritten.
PUSH_REGION = 9

# Charging detection thresholds.
CHARGE_POWER_THRESHOLD_KW = 0.5   # RealTimePower above this => charging
SOC_RISE_EPSILON_PCT = 0.05       # SoC rise above this => charging (fallback)

# REST fallback cadence (minutes).  Push is the primary source; this is a
# light cached-state refresh only - it never forces a server-side refresh
# (the kia_uvo reference cadence is 30 min scans / 4 h force refreshes, so
# 15 min cached polls stay well inside ToS-safe territory).
DEFAULT_POLL_INTERVAL_MINUTES = 15

# Replay-window guard: ignore a delivery whose VSS latestUpdateTime is
# more than this many seconds older than the newest one we have seen.
REPLAY_MAX_AGE_SECONDS = 3600

# Push reconnect backoff (seconds) - the library already reconnects
# internally; this loop only re-arms start_push if it reports stopped.
REARM_AFTER_SECONDS = 60

SESSIONS_COLUMNS = [
    "status",              # "start" while charging, "end" once complete
    "start_utc",           # ISO8601 UTC when charging began
    "end_utc",             # ISO8601 UTC when charging ended (set at end)
    "duration_min",        # minutes (set at end)
    "soc_start_pct",       # SoC % at session start
    "soc_end_pct",         # SoC % at session end (set at end)
    "soc_gain_pct",        # SoC gained during the session (set at end)
    "energy_kwh",          # energy added, kWh (set at end)
    "peak_power_kw",       # max RealTimePower seen (set at end)
    "plug_connected",      # 1/0 plug fastened at session start
    "odometer_km",         # odometer at session start
    "source",              # "push" for all rows written by this service
]


# ---------------------------------------------------------------------------
# VSS field extraction
# ---------------------------------------------------------------------------

def _dig(payload: dict, *path: str):
    """Walk nested dicts; return None as soon as a key is missing."""
    node = payload
    for key in path:
        if not isinstance(node, dict) or key not in node:
            return None
        node = node[key]
    return node


def _as_float(value) -> float | None:
    """Coerce a VSS number-ish value to float (None passes through)."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class VssStatus:
    """The handful of fields we map out of a CarStatus.Status payload."""
    soc_pct: float | None = None
    power_kw: float | None = None
    plug_connected: bool | None = None
    connector_locked: bool | None = None
    remain_ratio: float | None = None
    updated_at: str | None = None  # VSS latestUpdateTime, e.g. 20261228162218

    @classmethod
    def from_payload(cls, payload: dict) -> "VssStatus":
        green = ("state", "Vehicle", "Green")
        soc_raw = _dig(payload, *green,
                       "ChargingInformation", "Charging", "SoC", "Raw")
        power = _dig(payload, *green,
                     "Electric", "SmartGrid", "RealTimePower")
        fastening = _dig(payload, *green,
                         "ChargingInformation", "ConnectorFastening", "State")
        lock = _dig(payload, *green, "ChargingConnector", "LockState")
        ratio = _dig(payload, *green,
                     "BatteryManagement", "BatteryRemain", "Ratio")
        return cls(
            soc_pct=_as_float(soc_raw),
            power_kw=_as_float(power),
            # ConnectorFastening.State: 0 = not fastened, 1 = fastened
            # (observed idle 0 while unplugged).
            plug_connected=(int(fastening) == 1
                            if _as_float(fastening) is not None else None),
            connector_locked=(int(lock) == 1
                              if _as_float(lock) is not None else None),
            remain_ratio=_as_float(ratio),
            updated_at=str(payload.get("latestUpdateTime") or "") or None,
        )


# ---------------------------------------------------------------------------
# Charging session tracking
# ---------------------------------------------------------------------------

@dataclass
class ChargingSession:
    """One in-progress or finished charging event."""
    start_utc: datetime
    soc_start: float | None = None
    odometer_at_start: float | None = None
    plug_connected: bool | None = None
    last_soc: float | None = None
    last_power_kw: float | None = None
    peak_power_kw: float | None = None
    samples: int = 0
    started_logged: bool = False
    _last_updated_at: str | None = field(default=None, repr=False)


def _parse_vss_time(value: str | None):
    """Parse 'YYYYMMDDHHMMSS' (UTC per the hub) into an aware datetime."""
    if not value or len(value) != 14 or not value.isdigit():
        return None
    try:
        return datetime.strptime(value, "%Y%m%d%H%M%S").replace(
            tzinfo=timezone.utc)
    except ValueError:
        return None


class ChargingWatcher:
    """Feed VSS status deliveries in, detect charging sessions, persist.

    Thread-safety: feed() is called from the paho network thread; every
    public method takes the instance lock so the main loop can query or
    close sessions without racing the callback.  File I/O happens only on
    session start/end (rare), never per delivery.
    """

    def __init__(self, vehicle, sessions_path: Path,
                 capacity_kwh: float | None = None):
        self._lock = threading.Lock()
        self._vehicle = vehicle
        self._sessions_path = sessions_path
        self._capacity_kwh = capacity_kwh
        self._session: ChargingSession | None = None
        self._last_updated_at: str | None = None   # newest VSS time seen
        self._last_soc: float | None = None        # for rise detection

    # -- ingestion ----------------------------------------------------------

    def feed(self, status: VssStatus) -> None:
        """Process one decoded CarStatus.Status delivery. Never raises."""
        with self._lock:
            self._feed_locked(status)

    def _feed_locked(self, status: VssStatus) -> None:
        # Replay guard: the CCI broker replays ~60 min of backlog after a
        # reconnect.  Drop anything clearly older than the newest delivery.
        vss_time = _parse_vss_time(status.updated_at)
        newest = _parse_vss_time(self._last_updated_at)
        if vss_time and newest:
            age = (newest - vss_time).total_seconds()
            if age > REPLAY_MAX_AGE_SECONDS:
                logger.info(
                    "push: ignoring replayed delivery from %s (%.0f min old)",
                    status.updated_at, age / 60.0,
                )
                return
        if status.updated_at and (
                self._last_updated_at is None
                or status.updated_at > self._last_updated_at):
            self._last_updated_at = status.updated_at

        # Deduplicate identical consecutive deliveries (broker redelivery).
        if (status.soc_pct == self._last_soc
                and status.power_kw is not None
                and self._session is not None
                and status.updated_at == self._session._last_updated_at):
            return

        charging = self._is_charging(status)
        if charging and self._session is None:
            self._start_session_locked(status)
        elif charging and self._session is not None:
            self._update_session_locked(status)
        elif not charging and self._session is not None:
            self._close_session_locked(status)

        if status.soc_pct is not None:
            self._last_soc = status.soc_pct
        if self._session is not None:
            self._session._last_updated_at = status.updated_at

    def _is_charging(self, status: VssStatus) -> bool:
        """Charging = power above threshold, or SoC rising between pushes.

        The SoC-rise fallback covers cars that trickle-charge without
        reporting RealTimePower > 0; the epsilon filters sensor jitter.
        """
        if status.power_kw is not None:
            if status.power_kw >= CHARGE_POWER_THRESHOLD_KW:
                return True
        if (self._last_soc is not None and status.soc_pct is not None
                and status.soc_pct - self._last_soc > SOC_RISE_EPSILON_PCT):
            return True
        return False

    # -- session lifecycle ---------------------------------------------------

    def _start_session_locked(self, status: VssStatus) -> None:
        now = datetime.now(timezone.utc)
        self._session = ChargingSession(
            start_utc=now,
            soc_start=status.soc_pct,
            odometer_at_start=getattr(self._vehicle, "odometer", None),
            plug_connected=status.plug_connected,
            last_soc=status.soc_pct,
            last_power_kw=status.power_kw,
            peak_power_kw=status.power_kw,
        )
        self._write_session_row("start", self._session, end_utc=None)
        logger.info(
            "push: CHARGING START %s (SoC %s%%, plug=%s, power %s kW)",
            now.isoformat(timespec="seconds"), status.soc_pct,
            status.plug_connected, status.power_kw,
        )

    def _update_session_locked(self, status: VssStatus) -> None:
        session = self._session
        session.samples += 1
        session.last_soc = status.soc_pct
        session.last_power_kw = status.power_kw
        if status.power_kw is not None and (
                session.peak_power_kw is None
                or status.power_kw > session.peak_power_kw):
            session.peak_power_kw = status.power_kw

    def _close_session_locked(self, status: VssStatus) -> None:
        session = self._session
        self._session = None
        end_utc = datetime.now(timezone.utc)
        duration_min = round(
            (end_utc - session.start_utc).total_seconds() / 60.0, 1)
        soc_end = status.soc_pct if status.soc_pct is not None \
            else session.last_soc
        soc_gain = None
        if session.soc_start is not None and soc_end is not None:
            soc_gain = round(soc_end - session.soc_start, 2)
        energy_kwh = None
        if soc_gain is not None and self._capacity_kwh:
            energy_kwh = round(self._capacity_kwh * soc_gain / 100.0, 3)
        self._write_session_row(
            "end", session, end_utc=end_utc, duration_min=duration_min,
            soc_end=soc_end, soc_gain=soc_gain, energy_kwh=energy_kwh,
        )
        logger.info(
            "push: CHARGING END %s (duration %.0f min, SoC %s%% -> %s%%, "
            "+%s kWh, peak %s kW)",
            end_utc.isoformat(timespec="seconds"), duration_min,
            session.soc_start, soc_end, energy_kwh, session.peak_power_kw,
        )

    # -- persistence ---------------------------------------------------------

    def _write_session_row(self, status: str, session: ChargingSession,
                           end_utc=None, duration_min=None, soc_end=None,
                           soc_gain=None, energy_kwh=None) -> None:
        """Write one session row to charging_sessions.csv.

        A "start" row is appended when charging begins; the matching
        "end" row OVERWRITES that start row in place when the session
        finishes (matched on start_utc), so each session ends up as a
        single row instead of a redundant start/end pair repeating the
        same data.  If no start row is found (e.g. the service was
        restarted mid-session), the end row is appended instead.

        Failures are logged, never raised: a CSV hiccup must not take the
        push connection down.
        """
        row = {
            "status": status,
            "start_utc": session.start_utc.isoformat(timespec="seconds"),
            "end_utc": end_utc.isoformat(timespec="seconds")
                       if end_utc else "",
            "duration_min": duration_min if duration_min is not None else "",
            "soc_start_pct": "" if session.soc_start is None
                             else session.soc_start,
            "soc_end_pct": "" if soc_end is None else soc_end,
            "soc_gain_pct": "" if soc_gain is None else soc_gain,
            "energy_kwh": "" if energy_kwh is None else energy_kwh,
            "peak_power_kw": "" if session.peak_power_kw is None
                             else session.peak_power_kw,
            "plug_connected": "" if session.plug_connected is None
                              else int(session.plug_connected),
            "odometer_km": "" if session.odometer_at_start is None
                           else session.odometer_at_start,
            "source": "push",
        }
        try:
            self._sessions_path.parent.mkdir(parents=True, exist_ok=True)
            if status == "end":
                self._upsert_session_row_locked(row)
            else:
                self._append_session_row(row)
        except OSError as error:
            logger.warning(
                "push: could not write session row to %s (%s)",
                self._sessions_path, error,
            )

    def _append_session_row(self, row: dict) -> None:
        """Append one row to charging_sessions.csv (header if new file)."""
        is_new = (not self._sessions_path.exists()
                  or self._sessions_path.stat().st_size == 0)
        with open(self._sessions_path, "a", newline="",
                  encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=SESSIONS_COLUMNS)
            if is_new:
                writer.writeheader()
            writer.writerow(row)

    def _upsert_session_row_locked(self, row: dict) -> None:
        """Replace the matching "start" row with the end row, in place.

        Reads the existing CSV, swaps the first row whose status is
        "start" and whose start_utc matches for the completed end row,
        and rewrites the file atomically (temp file + os.replace).  If
        no start row matches, the end row is appended.  Any read error
        degrades to a plain append so session data is never lost.
        """
        path = self._sessions_path
        try:
            with open(path, "r", newline="", encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle))
        except FileNotFoundError:
            rows = []
        except (OSError, csv.Error) as error:
            logger.warning(
                "push: could not read %s for in-place update (%s); "
                "appending end row instead", path, error,
            )
            self._append_session_row(row)
            return

        replaced = False
        out_rows: list[dict] = []
        for existing in rows:
            if (not replaced
                    and existing.get("status") == "start"
                    and existing.get("start_utc") == row["start_utc"]):
                out_rows.append(row)
                replaced = True
            else:
                out_rows.append(existing)
        if not replaced:
            out_rows.append(row)

        tmp_path = path.with_suffix(path.suffix + ".tmp")
        with open(tmp_path, "w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=SESSIONS_COLUMNS)
            writer.writeheader()
            writer.writerows(out_rows)
        tmp_path.replace(path)
        if replaced:
            logger.debug("push: session start row replaced in place in %s",
                         path)
        else:
            logger.debug("push: no matching start row for %s; appended end "
                         "row to %s", row["start_utc"], path)

    # -- queries / shutdown --------------------------------------------------

    def close(self) -> None:
        """End any open session (e.g. on service shutdown) and log summary."""
        with self._lock:
            if self._session is not None:
                logger.info(
                    "push: closing open charging session started %s "
                    "(%d samples)",
                    self._session.start_utc.isoformat(timespec="seconds"),
                    self._session.samples,
                )
                self._close_session_locked(
                    VssStatus(soc_pct=self._session.last_soc)
                )

    @property
    def active_session(self) -> ChargingSession | None:
        with self._lock:
            return self._session


# ---------------------------------------------------------------------------
# Service wiring
# ---------------------------------------------------------------------------

def build_service(args, credentials: dict, config: dict, vm, vehicle,
                  paths: dict):
    """Create (watcher, capture) for the service loop.

    Installs the raw-delivery hook BEFORE start_push with an
    on_vss_delivery callback so every CarStatus.Status delivery is fed to
    the charging watcher as soon as it arrives.
    """
    sessions_path = paths["data_dir"] / "charging_sessions.csv"
    events_path = paths["data_dir"] / "push_events.jsonl"
    capacity_kwh, _source, _desc = (
        kia_common.resolve_battery_capacity_kwh(vehicle, config)
    )
    watcher = ChargingWatcher(
        vehicle, sessions_path, capacity_kwh=capacity_kwh
    )
    capture = DeliveryCapture(
        events_path,
        tz=kia_common.get_timezone(config),
        retention_days=config["paths"]["event_retention_days"],
    )

    def on_vss_delivery(topic: str, message) -> None:
        """Hook callback: feed VSS CarStatus.Status deliveries to watcher.

        Called by the parse hook for every delivery (already wrapped in a
        try/except there, so a mapping bug can never break the paho loop).
        The library's status callback drops the payload, so this raw hook
        is the only way to see the charging fields.
        """
        if message is None:
            return
        if (message.topic_group, message.topic_type) != (
                "CarStatus", "Status"):
            return
        payload = message.payload
        if not isinstance(payload, dict):
            logger.debug(
                "push: skipping non-dict CarStatus payload on %s", topic
            )
            return
        status = VssStatus.from_payload(payload)
        logger.debug(
            "push: SoC=%s%% power=%skW plug=%s remain=%s%%",
            status.soc_pct, status.power_kw, status.plug_connected,
            status.remain_ratio,
        )
        watcher.feed(status)

    # Install the raw-delivery hook BEFORE start_push: the library calls
    # api.parse_push_message per delivery, and our wrapper records every
    # delivery (including non-VSS groups) before the EU parser discards it,
    # then forwards VSS deliveries to the watcher via the callback.
    install_capture_hook(vm, capture, on_vss_delivery=on_vss_delivery)
    return watcher, capture


def run_service(args, credentials: dict, config: dict, vm, vehicle,
                vehicle_id: str, paths: dict,
                stop_event: threading.Event) -> int:
    """Main service loop. Returns 0 on clean shutdown, 1 on fatal error."""
    # Mirror start_push()'s own guard: False skips outright, None attempts
    # (the flow's metadata refines it). Push is a CCI-region feature.
    if getattr(vehicle.supports, "mqtt_push", None) is False:
        logger.error(
            "push: this vehicle (%s) does not support MQTT push; "
            "run with --region 9 (Europe/CCI)",
            credentials.get("region"),
        )
        return 1

    watcher, capture = build_service(args, credentials, config, vm,
                                     vehicle, paths)
    poll_interval = args.poll_interval_minutes * 60.0
    deadline = (time.monotonic() + args.duration
                if args.duration else None)
    last_poll = 0.0

    def _on_connection_change(connected: bool) -> None:
        logger.info("push: connection changed -> connected=%s", connected)
        if not connected and deadline is None:
            # Fallback: refresh via REST so cached state stays usable even
            # while the broker is down.
            try:
                vm.update_vehicle_with_cached_state(vehicle_id)
            except Exception as error:  # noqa: BLE001
                logger.warning("push: fallback refresh failed (%s)", error)

    vm.set_push_connection_change_callback(_on_connection_change)

    if not vm.start_push(vehicle_id):
        logger.error("push: start_push() failed; see logs above")
        capture.close()
        return 1

    logger.info(
        "push: service running (poll every %.0f min, sessions -> %s, "
        "raw events -> %s)%s",
        poll_interval / 60.0,
        paths["data_dir"] / "charging_sessions.csv",
        paths["data_dir"] / "push_events.jsonl",
        f", stopping in {args.duration}s" if args.duration else "",
    )

    # Clean shutdown on SIGINT/SIGTERM (e.g. `systemctl --user stop`):
    # set the stop event so the loop below exits via the normal finally
    # block (clean MQTT disconnect, flushed JSONL, session summary).
    def _on_signal(signum, _frame):
        stop_event.set()
        try:
            name = signal.Signals(signum).name
        except ValueError:
            name = str(signum)
        logger.info("push: received %s, shutting down", name)

    for _sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(_sig, _on_signal)

    try:
        while not stop_event.is_set():
            if deadline is not None and time.monotonic() >= deadline:
                logger.info("push: duration elapsed, shutting down")
                break
            now = time.monotonic()
            if (not args.no_fallback
                    and now - last_poll >= poll_interval):
                last_poll = now
                try:
                    vm.update_vehicle_with_cached_state(vehicle_id)
                    logger.debug("push: cached-state fallback poll done")
                except Exception as error:  # noqa: BLE001
                    logger.warning(
                        "push: cached-state fallback poll failed (%s)", error
                    )
            # Sleep in small slices so Ctrl-C / shutdown is responsive.
            stop_event.wait(5.0)
    except KeyboardInterrupt:
        logger.info("push: interrupted, shutting down")
    finally:
        try:
            vm.stop_push()
        except Exception as error:  # noqa: BLE001
            logger.debug("push: stop_push raised (%s)", error)
        watcher.close()
        capture.close()
        logger.info("push: service stopped; summary: %s",
                    capture.describe())
    return 0


def main(argv: list[str] | None = None) -> int:
    """Entry point: run the push service until stopped or --duration ends.

    Interface: takes optional argv (defaults to sys.argv[1:]); supports
    --config, --credentials, --duration, --poll-interval-minutes,
    --no-fallback, --region.  Returns 0 on success, 1 on any failure
    (logged).
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", help="path to config.toml")
    parser.add_argument("--credentials", help="path to credentials.json")
    parser.add_argument(
        "--duration", type=int, default=0,
        help="stop after this many seconds (0 = run until interrupted)",
    )
    parser.add_argument(
        "--poll-interval-minutes", type=float,
        default=DEFAULT_POLL_INTERVAL_MINUTES,
        help="minutes between REST cached-state fallback polls "
             f"(default: {DEFAULT_POLL_INTERVAL_MINUTES})",
    )
    parser.add_argument(
        "--no-fallback", action="store_true",
        help="disable the REST cached-state fallback (pure push mode)",
    )
    parser.add_argument(
        "--region", type=int, default=PUSH_REGION,
        help=f"API region override for push (default: {PUSH_REGION} = "
             "Europe/CCI; credentials.json is not modified)",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )

    try:
        config = kia_common.load_config(args.config)
        credentials = dict(kia_common.load_credentials(args.credentials))
        if credentials.get("region") != args.region:
            logger.info(
                "push: overriding region %s -> %s for MQTT push "
                "(credentials file untouched)",
                credentials.get("region"), args.region,
            )
        credentials["region"] = args.region

        paths = kia_common.paths_from_config(config)
        token_path = kia_common.token_cache_path(args.credentials)

        # Same connect flow as collect.py (cached token, re-login fallback).
        vm = connect_and_refresh(credentials, config, token_path)
        vehicle_id, vehicle = kia_common.select_vehicle(
            vm, config["vehicle"]["vin"]
        )

        stop_event = threading.Event()
        return run_service(args, credentials, config, vm, vehicle,
                           vehicle_id, paths, stop_event)
    except Exception:  # noqa: BLE001 - top-level guard
        logger.exception("push service failed")
        return 1


if __name__ == "__main__":
    sys.exit(main())
