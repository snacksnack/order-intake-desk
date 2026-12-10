"""Run one submit claim in this process against the sandbox, SIGKILLing this process at a hook point.

    python -m tests.integration.submit_child '<json: database_url, sandbox, kill_at>'

kill_at is `claimed` (job claimed, no attempt), `started` (attempt committed, nothing sent) or `sent` (the
destination answered, outcome not committed). Prints the result if it survives.
"""

import json
import os
import signal
import sys
import threading

from fastapi.testclient import TestClient

from harbor import submit_worker
from harbor.db import connect
from harbor.erp import ErpAdapter
from sandbox_erp.app import create_app
from sandbox_erp.settings import SandboxSettings


def main() -> int:
    cfg = json.loads(sys.argv[1])

    def hook(point: str) -> None:
        if point == cfg["kill_at"]:
            # As in crash_child: park this thread so it cannot send anything while the process dies.
            os.kill(os.getpid(), signal.SIGKILL)
            threading.Event().wait()

    sandbox = SandboxSettings(**cfg["sandbox"])
    adapter = ErpAdapter("http://sandbox", sandbox.api_token, client=TestClient(create_app(sandbox)))
    with connect(cfg["database_url"]) as conn:
        conn.autocommit = True
        result = submit_worker.work_one(conn, adapter, hook)
    print(json.dumps({"action": result and result.action}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
