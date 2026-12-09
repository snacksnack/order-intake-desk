"""Run one worker job with a canned model response, optionally SIGKILLing this process at a hook point.

    python -m tests.integration.worker_child '<json: settings, kill_at>'
"""

import json
import os
import signal
import sys
import threading
from types import SimpleNamespace

from harbor.cost import load_budget
from harbor.reference import load_reference
from harbor.settings import Settings
from harbor.storage import ObjectStore
from harbor.validation import SnapshotFacts
from harbor.worker import work_one
from tests.test_extraction import StubMessages, payload, response


def main() -> int:
    cfg = json.loads(sys.argv[1])
    settings = Settings(**cfg["settings"])

    def hook(point: str) -> None:
        if point == cfg["kill_at"]:
            os.kill(os.getpid(), signal.SIGKILL)
            threading.Event().wait()   # never let this thread run on past the kill (see crash_child.py)

    client = SimpleNamespace(messages=StubMessages([response(payload())]))
    work_one(settings, ObjectStore(settings), client, load_budget(), SnapshotFacts(load_reference("v1")), hook=hook)
    return 0


if __name__ == "__main__":
    sys.exit(main())
