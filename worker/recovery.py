"""Read-only local export of a quarantined task's Git changes for manual review."""
import argparse
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sys
import tarfile

from worker.outbox import Outbox
from worker.runner import MAX_FILE, MAX_TOTAL, safe
from hub.limits import MAX_GIT_CHANGES


def export_changes(directory, task_id, output):
    if not re.fullmatch(r"[0-9a-f]{32}", task_id):
        raise ValueError("Invalid task ID")
    try:
        (directory / (task_id + ".guard")).lstat()
    except FileNotFoundError:
        pass
    else:
        raise ValueError("Unconfirmed record")

    body, _ = Outbox._read(directory / (task_id + ".unresolved"))
    changes = body.get("changes")
    if not isinstance(changes, list) or not 1 <= len(changes) <= MAX_GIT_CHANGES:
        raise ValueError("Missing or invalid changes")
    entries, files, seen = [], {}, set()
    total = 0
    for change in changes:
        path = safe(change["path"])
        if path in seen:
            raise ValueError("Duplicate change")
        seen.add(path)
        if change.get("delete") is True:
            entries.append({"path": path, "delete": True})
            continue
        mode = change.get("mode", "100644")
        data = base64.b64decode(change["base64"], validate=True)
        total += len(data)
        if mode not in ("100644", "100755") or len(data) > MAX_FILE or total > MAX_TOTAL:
            raise ValueError("Invalid mode or size")
        files["files/" + path] = data
        entries.append({"path": path, "mode": mode, "sha256": hashlib.sha256(data).hexdigest()})

    # Never export a lease, original request, CLI logs, or auto-executable files.
    files["manifest.json"] = json.dumps({"task_id": task_id, "changes": entries},
                                        ensure_ascii=False, indent=2).encode()
    with tarfile.open(fileobj=output, mode="w|") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.mode = 0o600
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task_id")
    args = parser.parse_args()
    if sys.stdout.isatty():
        parser.error("Redirect stdout to a private tar file")
    try:
        export_changes(Path(os.getenv("OUTBOX_DIR", "/outbox")), args.task_id, sys.stdout.buffer)
    except (ValueError, TypeError, KeyError, OSError, AttributeError, RecursionError):
        sys.exit("Export failed. Check the ID, unresolved record, guard and destination.")
