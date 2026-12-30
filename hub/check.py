"""Post-install check executed inside the running Hub. Never submit a task."""
from contextlib import closing
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time

from . import VERSION


def inspect_database(path, worker_id, expected_cli, timeout=55):
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
        if db.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
            raise RuntimeError("SQLite quick_check 未通过，请保留现场并检查备份")
        for query in ("SELECT request_id FROM submission_keys LIMIT 0",
                      "SELECT payload_hash FROM result_receipts LIMIT 0",
                      "SELECT delivery_commit,usage FROM tasks LIMIT 0"):
            db.execute(query)
        stop = time.monotonic() + timeout
        while True:
            row = db.execute(
                "SELECT b.release,w.version FROM workers w JOIN worker_builds b USING(id) "
                "WHERE w.id=? AND w.seen>=?", (worker_id, int(time.time()) - 120)
            ).fetchone()
            if row:
                break
            if time.monotonic() >= stop:
                raise RuntimeError("当前 Worker 未上报，请检查 worker 日志及连接")
            time.sleep(1)
        if row[0] != VERSION:
            raise RuntimeError("Worker 与 Hub 版本不一致，请同时重建两个服务")
        # Match the version token in the CLI banner. An explicit npm tag
        # can resolve to any version, but the banner must still contain one.
        match = re.search(r"(?<![\d.])\d+\.\d+\.\d+(?:-[\w.-]+)?(?:\+[\w.-]+)?(?![\d.])", row[1])
        if not match:
            raise RuntimeError("Worker 未报告可识别的 CLI 版本")
        actual = match.group()
        if re.fullmatch(r"v?\d+\.\d+\.\d+(?:[-+][\w.+-]+)?", expected_cli):
            if actual != expected_cli.removeprefix("v"):
                raise RuntimeError(f"CLI 实际为 {actual}，与配置 {expected_cli} 不一致")
        lock = db.execute("SELECT value FROM settings WHERE key='backup_lock'").fetchone()
        locked=bool(lock and json.loads(lock[0]))
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mgmt_admission'").fetchone():
            mode=db.execute("SELECT mode FROM mgmt_admission WHERE id=1").fetchone()
            if not mode or mode[0] not in ('open','freezing','sealed','recovery'):
                raise RuntimeError("Invalid persisted maintenance state")
            locked=locked or mode[0]!='open'
        return actual,locked


def check(release, expected_cli, worker_host, auto_proof=None, hub_image=None, worker_image=None):
    if release != VERSION or not worker_host:
        raise RuntimeError("本地源码与 Hub 版本不一致或 Worker 身份缺失")
    deadline=time.monotonic()+55
    while True:
        try:
            with closing(HTTPConnection("127.0.0.1",8080,timeout=5)) as conn:
                conn.request("GET","/healthz");response=conn.getresponse()
                body=json.load(response)
                if response.status==200 and body.get("version")==VERSION:break
                if response.status==200 and body.get("version")!=VERSION:
                    raise RuntimeError("Hub 健康版本不一致")
        except (OSError,ValueError):
            pass
        if time.monotonic()>=deadline:raise RuntimeError("Hub 健康检查未通过")
        time.sleep(1)
    actual, locked = inspect_database(os.getenv("HUB_DB", "/data/hub.sqlite3"), worker_host + "-0", expected_cli)
    print(f"升级自检通过 · Hub {VERSION} · Worker {VERSION} · CLI {actual} · SQLite 正常")
    if auto_proof is not None:
        from .maintenance import admission
        from .recovery_admin import _load_binding,_validate_auto
        p=Path(os.getenv("HUB_DB","/data/hub.sqlite3"))
        proof=json.loads(auto_proof);_validate_auto(proof)
        if actual!=expected_cli or proof['release']!=VERSION:
            raise ValueError("Automatic upgrade requires exact CLI and target version")
        stop=time.monotonic()+65
        while True:
            with closing(sqlite3.connect(p)) as db:
                b=_load_binding(db)
                if not b or b.get('auto')!=proof:
                    raise ValueError("Automatic upgrade binding mismatch")
                token=b['epoch']
                state=db.execute('SELECT mode,epoch FROM mgmt_admission WHERE id=1').fetchone()
                if state==('open',token):
                    # A prior exact release may have succeeded immediately
                    # before Caddy start or marker cleanup failed. Do not
                    # freeze, rebuild, reopen or reapply recovery on retry.
                    receipt=db.execute("SELECT detail FROM mgmt_audit WHERE effect='maintenance.release-inplace' AND target=? AND state='open' ORDER BY seq DESC LIMIT 1",(token,)).fetchone()
                    if not receipt or json.loads(receipt[0])!={'hub':hub_image,'worker':worker_image,'cli':actual}:
                        raise ValueError("Automatic completion receipt does not match current images")
                    print("Automatic in-place release already verified")
                    break
            try:
                admission(p,'release-inplace',token,reviewed=True,enforce_reserve=True,
                          auto={'proof':proof,'hub_image':hub_image,'worker_image':worker_image,'cli':actual})
                print("Automatic in-place release verified")
                break
            except ValueError:
                if time.monotonic()>=stop:raise
                time.sleep(2)
        locked=False # exact auto release or already-verified completion
    if locked:
        print("备份维护锁仍生效，核对恢复状态前请勿解锁。")


if __name__ == "__main__":
    try:
        check(*sys.argv[1:])
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
        sys.exit("升级自检失败，检查 docker compose ps 和服务日志。"+str(error))
