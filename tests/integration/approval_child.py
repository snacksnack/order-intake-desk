"""Approve one case through the API in this process, optionally SIGKILLing this process at a hook point.

    python -m tests.integration.approval_child '<json: settings, case_id, body, kill_at>'

kill_at is `approval_before_commit` (approval, intent, job, event and request inserted, COMMIT not sent) or
`approval_after_commit` (committed, response not built). Prints {"status": ..., "body": ...} if it survives.
"""

import json
import os
import signal
import sys
import threading

from fastapi.testclient import TestClient

from harbor.api.app import create_app
from harbor.settings import Settings


def main() -> int:
    cfg = json.loads(sys.argv[1])

    def hook(point: str) -> None:
        if point == cfg.get("kill_at"):
            # As in crash_child: park this thread so it cannot send COMMIT while the process dies.
            os.kill(os.getpid(), signal.SIGKILL)
            threading.Event().wait()

    client = TestClient(create_app(Settings(**cfg["settings"]), hook=hook), headers={"Origin": "http://testserver"})
    r = client.post(f"/api/cases/{cfg['case_id']}/approve", json=cfg["body"])
    print(json.dumps({"status": r.status_code, "body": r.json()}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
