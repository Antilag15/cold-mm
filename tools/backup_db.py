"""Snapshot the live database, safely, while the app keeps running.

    python tools/backup_db.py                 # into DATA_DIR/backups, keep 14
    python tools/backup_db.py --keep 30 --dir /mnt/backups

Uses SQLite's online backup API, so the copy is consistent even while the web
app and the worker are writing. Run it from cron / a systemd timer:

    15 3 * * *  cd /srv/coldmm && .venv/bin/python tools/backup_db.py

The database maps every deal to the derivation index of its deposit address,
so keep backups together with (but not in the same place as) your offline
seed phrases: the seeds recreate the keys, the database says which ones hold
funds. The backup contains no keys or seeds.
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.config import data_dir                 # noqa: E402

PREFIX = "automm-"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--dir", help="where to write (default DATA_DIR/backups)")
    parser.add_argument("--keep", type=int, default=14, help="how many snapshots to keep")
    args = parser.parse_args()

    base = data_dir()
    source = os.path.join(base, "automm.sqlite3")
    if not os.path.exists(source):
        print(f"no database at {source}", file=sys.stderr)
        return 1
    directory = args.dir or os.path.join(base, "backups")
    os.makedirs(directory, exist_ok=True)
    target = os.path.join(directory, f"{PREFIX}{time.strftime('%Y%m%d-%H%M%S')}.sqlite3")

    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=30)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
        ok = dst.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        dst.close()
        src.close()
    if not ok:
        os.remove(target)
        print("the snapshot failed its integrity check - nothing kept", file=sys.stderr)
        return 1
    os.chmod(target, 0o600)

    old = sorted(f for f in os.listdir(directory) if f.startswith(PREFIX) and f.endswith(".sqlite3"))
    for name in old[:-max(args.keep, 1)]:
        os.remove(os.path.join(directory, name))
    print(f"{target} ({os.path.getsize(target) // 1024} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
