"""Run one PDF upload through the API in this process, optionally killing the process at an injection point.

    python -m tests.integration.crash_child '<json: settings, key, path, kill_at>'

kill_at sends SIGKILL to this process: no exception handling, no transaction cleanup, no connection close. It is
the closest a test gets to a power cut. Prints {"status": ..., "case_id": ...} if it survives.
"""

import json
import os
import signal
import sys
import threading
from pathlib import Path

from fastapi.testclient import TestClient

from harbor.api.app import create_app
from harbor.settings import Settings


def main() -> int:
    cfg = json.loads(sys.argv[1])

    def hook(point: str) -> None:
        if point == cfg.get("kill_at"):
            # The handler runs on a worker thread. A process-directed SIGKILL may be taken on another thread, and
            # this one could run on for a moment (and send COMMIT) before the process dies. Park it instead.
            os.kill(os.getpid(), signal.SIGKILL)
            threading.Event().wait()

    client = TestClient(create_app(Settings(**cfg["settings"]), hook=hook), headers={"Origin": "http://testserver"})
    data = Path(cfg["path"]).read_bytes()
    r = client.post("/api/intakes", files={"file": (Path(cfg["path"]).name, data, "application/pdf")},
                    headers={"Idempotency-Key": cfg["key"]})
    body = r.json()
    print(json.dumps({"status": r.status_code, "case_id": body.get("case", {}).get("case_id")}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
