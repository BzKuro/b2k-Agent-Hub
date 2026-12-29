"""Local operator's backup gate; never contacts WorkBuddy or opens HTTP endpoints."""
import argparse
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time


def expire_catalog(conn, job, timestamp):
    """Caller holds the same write lock as the worker's catalog claim."""
    if (job.get("status") in ("queued", "running") and type(job.get("expires")) is int
            and 0 < job["expires"] < timestamp):
        job = {"status": "failed", "error": "Catalog request expired", "finished": timestamp}
        conn.execute("UPDATE settings SET value=? WHERE key='catalog_job'", (json.dumps(job),))
    return job


def gate(path, action, token=None):
    # Refuse missing DBs, unknown state, and active work. The same IMMEDIATE
    # transaction serializes with claim/catalog_claim; dashboard pause changes
    # cannot remove this separate gate.
    if action != "unlock-restored" and not re.fullmatch(r"[0-9a-f]{32}", token or ""):
        raise ValueError("Invalid backup lock token")
    conn = sqlite3.connect(Path(path).resolve().as_uri()+"?mode=rw", uri=True, timeout=15)
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT value FROM settings WHERE key='backup_lock'").fetchone()
            current = json.loads(row[0]) if row else ""
            if not isinstance(current, str):
                raise ValueError("Invalid backup lock state")
            if action == "acquire":
                if current:
                    raise ValueError("A backup gate is already active")
                row = conn.execute("SELECT value FROM settings WHERE key='catalog_job'").fetchone()
                if not row:
                    raise ValueError("Missing catalog state")
                catalog = expire_catalog(conn, json.loads(row[0]), int(time.time()))
                active = conn.execute("SELECT COUNT(*) FROM tasks WHERE status IN ('running','publishing')").fetchone()[0]
                if active or catalog.get("status") == "running":
                    raise ValueError("Running/publishing task or catalog refresh; wait for completion and retry")
                conn.execute("INSERT INTO settings(key,value) VALUES('backup_lock',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (json.dumps(token),))
            elif action == "release":
                # Safe to retry after an ambiguous acquire response. Never
                # release a different backup process's lock.
                if current == token:
                    conn.execute("DELETE FROM settings WHERE key='backup_lock'")
            elif action == "unlock-restored":
                conn.execute("DELETE FROM settings WHERE key='backup_lock'")
            else:
                raise ValueError("Unknown backup gate action")
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("acquire", "release", "unlock-restored"))
    parser.add_argument("token", nargs="?")
    parser.add_argument("--confirm-restored", action="store_true")
    args = parser.parse_args()
    if args.action == "unlock-restored" and not args.confirm_restored:
        parser.error("inspect the isolated restored data first; stop other backup processes")
    try:
        gate(os.getenv("HUB_DB", "/data/hub.sqlite3"), args.action, args.token)
    except (ValueError, TypeError, AttributeError, sqlite3.Error) as error:
        print("Backup gate failed: "+str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
