#!/usr/bin/env python3
"""Capture live Kia Service Hub MQTT push deliveries to a JSONL file.

Why
---
collect.py samples the car twice a day by polling the REST API, which
assumes the car sits at home overnight and is not charged away.  The Kia
Connect API also offers a push facility (MQTT over TLS): the
hyundai_kia_connect_api library subscribes to per-vehicle topics and
delivers status updates as they happen.  This script runs that push
subscription continuously and records EVERY raw delivery, so we can see
the real payload shapes the EU Service Hub sends for the PV5 (including
charging events while away from home) before building an event log on
top of them.

How it captures
---------------
The library's push session parses each delivery and then discards the
payload: VehicleManager's status callback only receives (vehicle_id,
topic_type).  Rather than modify the installed library, this script
wraps ``vm.api.parse_push_message`` at runtime on the region API
instance.  The wrapper calls the original parser, then appends one JSON
line per delivery - topic, raw payload as hex, and the parsed PushMessage
(or null for unknown topics) - to the output file.  Deliveries arrive on
paho's network thread, so the writer holds a lock.

The wrapper is installed BEFORE start_push() and on the same api
instance the push session uses, so every delivery is seen transparently
and the library survives updates untouched.

Region
------
MQTT push is only implemented by the CCI/GSPA lineage of the API
(region 9, REGION_EUROPE_CCI, for Kia EU accounts); region 1
(KiaUvoApiEU) raises NotImplementedError from get_push_broker_info().
This script therefore defaults to --region 9 and overrides the region
in the credentials dict at runtime, so credentials.json (used by
collect.py on region 1) is left untouched.  The cached token already
carries the CCI fields, so no re-login is normally needed.

Usage
-----
    push_capture.py [--config FILE] [--credentials FILE]
                    [--duration SECONDS] [--output FILE] [--region N]

Runs until --duration elapses (default: forever, stop with Ctrl-C).
Each run APPENDS to data/push_capture.jsonl by default.  A summary of
what was seen is printed on exit.  Returns 0 on success, 1 on failure
so cron/service managers can detect problems.
"""

from __future__ import annotations

import argparse
import dataclasses
import gzip
import json
import logging
import shutil
import threading
import time
from collections import Counter
from datetime import datetime, timedelta
from datetime import date as date_type
from pathlib import Path

import kia_common
from collect import connect_and_refresh
from kia_common import logger

DEFAULT_OUTPUT_NAME = "push_capture.jsonl"
# Region 9 = REGION_EUROPE_CCI: the only Kia EU implementation with
# MqttServiceHubMixin (get_push_broker_info / parse_push_message).
DEFAULT_PUSH_REGION = 9


class DeliveryCapture:
    """Thread-safe JSONL recorder for raw MQTT push deliveries.

    Interface: constructed with the output Path and a timezone (used to
    stamp each record with a local ISO timestamp); record() appends one
    JSON line per delivery and may be called from any thread (paho
    deliveries run on the network thread).  describe() summarises what
    was recorded, for printing on exit.

    Retention: the raw log grows ~15 KB per delivery, so the file rolls
    over at local midnight.  On the first record of a new day the
    finished file is gzipped to ``<stem>-YYYY-MM-DD.jsonl.gz`` (the date
    being the day it covers) and a fresh empty log is started.  After
    each rollover - and once at startup - rotated days older than
    ``retention_days`` are deleted (``None`` keeps them forever).
    """

    def __init__(self, path: Path, tz, retention_days: int | None = 30):
        self._path = path
        self._tz = tz
        self._retention_days = retention_days
        self._lock = threading.Lock()
        self._total = 0
        self._bytes = 0
        self._rotations = 0
        self._by_type: Counter[tuple[str, str] | None] = Counter()
        self._current_day: date_type | None = None
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = open(self._path, "a", encoding="utf-8")
        with self._lock:
            self._sweep_retention(datetime.now(self._tz).date())

    def record(self, topic: str, payload: bytes, message) -> None:
        """Append one delivery record; safe to call from any thread."""
        ts = time.time()
        now = datetime.fromtimestamp(ts, self._tz)
        record = {
            "ts": ts,
            "local": now.isoformat(timespec="milliseconds"),
            "topic": topic,
            "bytes": payload.hex(),
            "parsed": (
                dataclasses.asdict(message) if message is not None else None
            ),
        }
        line = json.dumps(record, ensure_ascii=False)
        with self._lock:
            self._maybe_rotate(now)
            self._handle.write(line + "\n")
            self._handle.flush()
            self._total += 1
            self._bytes += len(payload)
            if message is None:
                self._by_type[None] += 1
            else:
                self._by_type[(message.topic_group, message.topic_type)] += 1

    def _maybe_rotate(self, now: datetime) -> None:
        """Gzip and reset the log when the local day changes.

        Must be called with ``self._lock`` held.  The finished file is
        named after the day it *covers* (the day we last recorded on),
        not the new day.
        """
        day = now.date()
        if self._current_day is None:
            self._current_day = day
            return
        if day == self._current_day:
            return
        finished_day = self._current_day
        self._current_day = day
        self._handle.close()
        gz_path = self._path.with_name(
            f"{self._path.stem}-{finished_day.isoformat()}.jsonl.gz"
        )
        with open(self._path, "rb") as raw_file:
            with gzip.GzipFile(gz_path, "wb") as gz_file:
                shutil.copyfileobj(raw_file, gz_file)
        self._path.unlink()
        self._handle = open(self._path, "a", encoding="utf-8")
        self._rotations += 1
        logger.info(
            "Rolled over %s -> %s (%d total)", self._path.name, gz_path.name,
            self._rotations,
        )
        self._sweep_retention(day)

    def _sweep_retention(self, today) -> None:
        """Delete rotated .gz files older than the retention window.

        Must be called with ``self._lock`` held.  ``today`` is a date
        object.  A file covering day D is kept while
        ``today - D <= retention_days``.
        """
        if not self._retention_days or self._retention_days <= 0:
            return
        cutoff = today - timedelta(days=self._retention_days)
        pattern = f"{self._path.stem}-*.jsonl.gz"
        for gz_path in sorted(self._path.parent.glob(pattern)):
            stem = gz_path.name[len(self._path.stem) + 1:-len(".jsonl.gz")]
            try:
                day = datetime.strptime(stem, "%Y-%m-%d").date()
            except ValueError:
                continue  # not one of ours
            if day < cutoff:
                try:
                    gz_path.unlink()
                    logger.info(
                        "Retention: deleted %s (day %s older than %d days)",
                        gz_path.name, day.isoformat(), self._retention_days,
                    )
                except OSError as exc:
                    logger.warning(
                        "Retention: could not delete %s: %s", gz_path, exc
                    )

    def close(self) -> None:
        with self._lock:
            self._handle.close()

    def describe(self) -> str:
        """Human-readable summary of the recorded deliveries."""
        with self._lock:
            total, size = self._total, self._bytes
            rotations, by_type = self._rotations, dict(self._by_type)
        parts = [f"{total} deliveries, {size} payload bytes"]
        if rotations:
            parts.append(f"{rotations} daily rollovers")
        if by_type:
            details = ", ".join(
                f"{key if key else 'unparsed'}: {count}"
                for key, count in sorted(by_type.items(), key=lambda item: str(item[0]))
            )
            parts.append(details)
        return "; ".join(parts)


def install_capture_hook(vm, capture: DeliveryCapture,
                         on_vss_delivery=None) -> None:
    """Wrap vm.api.parse_push_message so every delivery is recorded.

    Interface: takes the connected VehicleManager, the open capture
    writer, and an optional ``on_vss_delivery(topic, message)`` callback.
    Sets an instance attribute on the region API object; the push session
    calls ``self._api.parse_push_message(topic, payload)`` per delivery,
    so the wrapper is picked up transparently.  MUST be called before
    vm.start_push() on the same manager instance.

    The callback is invoked for EVERY delivery (the caller filters by
    topic_group/topic_type, e.g. for VSS CarStatus.Status messages);
    ``message`` is the parsed PushMessage (or None if the region parser
    failed to decode).  It must never raise - exceptions are caught,
    logged and swallowed so a mapping bug can never break the paho
    network thread.
    """
    api = vm.api
    original = api.parse_push_message

    def parse_and_capture(topic: str, payload: bytes):
        message = original(topic, payload)
        try:
            capture.record(topic, payload, message)
        except Exception:  # noqa: BLE001 - capture must never break push
            logger.exception("push_capture: failed to record a delivery")
        if on_vss_delivery is not None:
            try:
                on_vss_delivery(topic, message)
            except Exception:  # noqa: BLE001 - never break push delivery
                logger.exception(
                    "push_capture: on_vss_delivery callback failed"
                )
        return message

    api.parse_push_message = parse_and_capture


def main(argv: list[str] | None = None) -> int:
    """Entry point: run the push subscription and record deliveries.

    Interface: takes optional argv (defaults to sys.argv[1:]); supports
    --config, --credentials, --duration and --output.  Returns 0 on
    success (including a clean Ctrl-C), 1 on any failure (logged).
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", help="path to config.toml")
    parser.add_argument("--credentials", help="path to credentials.json")
    parser.add_argument(
        "--duration",
        type=float,
        default=0.0,
        help="stop after this many seconds (default: run until Ctrl-C)",
    )
    parser.add_argument(
        "--output",
        help=f"path of the JSONL capture file (default: data/{DEFAULT_OUTPUT_NAME})",
    )
    parser.add_argument(
        "--region",
        type=int,
        default=DEFAULT_PUSH_REGION,
        help=(
            "API region to connect with (default: %(default)s = "
            "REGION_EUROPE_CCI, the only Kia EU implementation with MQTT "
            "push; overrides the region in the credentials file for this "
            "run only)"
        ),
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )

    try:
        config = kia_common.load_config(args.config)
        credentials = kia_common.load_credentials(args.credentials)
        if credentials.get("region") != args.region:
            logger.info(
                "Overriding API region %s -> %s for push (credentials "
                "file left untouched)",
                credentials.get("region"), args.region,
            )
            credentials = dict(credentials, region=args.region)
        paths = kia_common.paths_from_config(config)
        local_timezone = kia_common.get_timezone(config)
        output_path = (
            Path(args.output)
            if args.output
            else paths["data_dir"] / DEFAULT_OUTPUT_NAME
        )

        # Connect to the Kia Connect API and refresh vehicle state,
        # reusing the token from the previous run when possible.
        token_path = kia_common.token_cache_path(args.credentials)
        vm = connect_and_refresh(credentials, config, token_path)
        vehicle_id, vehicle = kia_common.select_vehicle(
            vm, config["vehicle"]["vin"]
        )

        if vehicle.supports.mqtt_push is False:
            logger.error(
                "Vehicle %s does not support MQTT push (supports.mqtt_push "
                "is False); nothing to capture",
                vehicle_id,
            )
            return 1

        capture = DeliveryCapture(
            output_path,
            local_timezone,
            retention_days=config["paths"]["event_retention_days"],
        )
        install_capture_hook(vm, capture)

        # Log push connection state changes so gaps in the capture are
        # visible in the service log.
        def on_connection_change(connected: bool) -> None:
            logger.info("Push connection changed: connected=%s", connected)

        def on_push_status(push_vehicle_id: str, topic_type: str) -> None:
            logger.info(
                "Push status delivery for %s (topic_type=%s)",
                push_vehicle_id, topic_type,
            )

        vm.set_push_connection_change_callback(on_connection_change)
        vm.set_push_status_callback(on_push_status)

        started = vm.start_push(vehicle_id)
        if not started:
            logger.error(
                "start_push() returned False for %s; push is unavailable "
                "(no broker info or registration rejected)",
                vehicle_id,
            )
            capture.close()
            return 1

        logger.info(
            "Capturing push deliveries for %s to %s (duration=%s)",
            vehicle_id, output_path, args.duration or "unlimited",
        )

        deadline = None if args.duration <= 0 else time.monotonic() + args.duration
        try:
            while True:
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    time.sleep(min(remaining, 30.0))
                else:
                    time.sleep(30.0)
        except KeyboardInterrupt:
            logger.info("Interrupted; stopping push capture")
        finally:
            try:
                vm.stop_push()
            except Exception:  # noqa: BLE001 - shutdown must not mask results
                logger.exception("Error stopping push session")
            capture.close()

        logger.info(
            "Captured %s -> %s", capture.describe(), output_path
        )
        return 0
    except Exception:  # noqa: BLE001 - top-level guard for cron/service
        logger.exception("Push capture failed")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
