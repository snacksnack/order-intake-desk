"""Record one fault-injection run for the case study headline (RC1-757, ADR 0046 Q5).

Runs tests/integration/test_recovery_measurement.py once with more repeats and writes its record to
eval/results/faults/run-<id>.json: commit, times, each case's scenario and counts, and the headline counts, all read
from the sandbox's tables and Harbor's evidence rows. No model spend (extraction is stubbed).

The headline quotes a record, never a number typed into a doc. A record is never overwritten: a later run adds a file.
Refuses a dirty tree, and (unless --scratch) any branch but main, so the commit in the record is the code that ran.

    docker compose up -d --wait
    uv run python scripts/record_fault_run.py --repeats 10            # on main, clean tree
    uv run python scripts/record_fault_run.py --repeats 1 --scratch   # try it anywhere; writes to the scratch dir
"""

import argparse
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "eval" / "results" / "faults"
TEST = "tests/integration/test_recovery_measurement.py"


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, check=True, capture_output=True, text=True).stdout.strip()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repeats", type=int, default=10, help="repeats of each of the seven scenarios")
    parser.add_argument("--scratch", type=Path, help="write here instead of eval/results/faults; any branch allowed")
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be at least 1")

    if _git("status", "--porcelain"):
        print("refused: the working tree is not clean; the record must name the code that ran", file=sys.stderr)
        return 2
    branch = _git("rev-parse", "--abbrev-ref", "HEAD")
    if args.scratch is None and branch != "main":
        print(f"refused: on {branch}; a recorded run is taken on main (use --scratch to try it)", file=sys.stderr)
        return 2

    commit = _git("rev-parse", "HEAD")
    run_id = f"rc1-757-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-r{args.repeats}"
    out_dir = args.scratch or RESULTS
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"run-{run_id}.json"
    if out.exists():
        print(f"refused: {out} exists; records are never overwritten", file=sys.stderr)
        return 2

    env = {**os.environ, "HARBOR_FAULT_RUN_REPEATS": str(args.repeats), "HARBOR_FAULT_RUN_RECORD": str(out),
           "HARBOR_FAULT_RUN_COMMIT": commit}
    result = subprocess.run([sys.executable, "-m", "pytest", "-q", TEST], cwd=ROOT, env=env)
    if not out.exists():
        print("no record written: the run stopped before counting", file=sys.stderr)
        return result.returncode or 1
    print(f"record: {out.relative_to(ROOT) if out.is_relative_to(ROOT) else out} (pytest exit {result.returncode})")
    return result.returncode


if __name__ == "__main__":
    sys.exit(main())
