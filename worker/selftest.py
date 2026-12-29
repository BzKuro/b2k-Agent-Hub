"""Run a synthetic task in the actual packaged Worker, without an account."""
import base64
import json
from pathlib import Path
import sys
import tempfile

from worker import catalog, runner
from worker.outbox import Outbox


class Fixture:
    def command(self, task, prompt):
        return [sys.executable, "-c", """
import json
from pathlib import Path
Path('../out/check.txt').write_bytes(b'B2K_OK')
print(json.dumps({'type': 'result', 'result': 'B2K_OK', 'usage': {'output_tokens': 1}}))
"""]


def main():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        runner.ROOT = runner.HOME = root
        box = Outbox(root / "results")
        job = dict(id="a" * 32, mode="workspace", instruction="offline check", timeout=10)
        runner.run_task(job, lambda: False, Fixture(),
                        persist=lambda result: box.save(dict(result, id=job["id"], worker="test", lease="test")))
        record = json.loads((box.root / (job["id"] + ".pending")).read_bytes())
        if (record["status"] != "succeeded" or record["summary"] != "B2K_OK"
                or record["usage"]["output_tokens"] != 1
                or base64.b64decode(record["artifacts"]["check.txt"]) != b"B2K_OK"):
            raise RuntimeError("Worker image self-test failed: " + record["error"])
        print("Worker", catalog.VERSION, "offline task OK")


if __name__ == "__main__":
    main()
