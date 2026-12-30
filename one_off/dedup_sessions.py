#!/usr/bin/env python3
"""One-off cleanup: drop redundant start rows from charging_sessions.csv.

push_service.py now stores a single row per charging session: the start
row is overwritten in place when the session ends.  Older files may
still contain both a start row and its matching end row (same
start_utc).  This script removes every start row that has a matching
end row and rewrites the file atomically.  Start rows WITHOUT a
matching end row (sessions still in progress) are kept untouched.

Usage:
    python dedup_sessions.py [PATH] [--dry-run] [--no-backup]

PATH defaults to data/charging_sessions.csv next to this script.
A .bak copy of the original is written unless --no-backup is given.
"""
import argparse
import csv
import shutil
import sys
from pathlib import Path

DEFAULT_PATH = Path(__file__).resolve().parent / "data" / "charging_sessions.csv"


def dedup(path: Path, dry_run: bool, backup: bool) -> int:
    """Returns 0 on success (including nothing-to-do), 1 on error."""
    if not path.exists():
        print(f"error: {path} does not exist", file=sys.stderr)
        return 1

    with open(path, "r", newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        fieldnames = reader.fieldnames
        rows = list(reader)

    if not fieldnames:
        print(f"{path}: empty file, nothing to do")
        return 0

    end_keys = {row.get("start_utc") for row in rows
                if row.get("status") == "end"}
    kept = [row for row in rows
            if not (row.get("status") == "start"
                    and row.get("start_utc") in end_keys)]
    removed = len(rows) - len(kept)

    if removed == 0:
        print(f"{path}: nothing to do ({len(rows)} rows already clean)")
        return 0

    if dry_run:
        print(f"{path}: would remove {removed} redundant start row(s), "
              f"keep {len(kept)}")
        return 0

    if backup:
        shutil.copy2(path, path.with_suffix(path.suffix + ".bak"))

    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with open(tmp_path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(kept)
    tmp_path.replace(path)

    print(f"{path}: removed {removed} redundant start row(s), "
          f"kept {len(kept)} row(s)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("path", nargs="?", type=Path, default=DEFAULT_PATH,
                        help="charging_sessions.csv to clean up "
                             "(default: %(default)s)")
    parser.add_argument("--dry-run", action="store_true",
                        help="report what would change without writing")
    parser.add_argument("--no-backup", action="store_true",
                        help="do not write a .bak copy of the original")
    args = parser.parse_args()
    return dedup(args.path, args.dry_run, not args.no_backup)


if __name__ == "__main__":
    sys.exit(main())
