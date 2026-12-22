"""Fail if a built application image contains expected answers or answer-bearing code (ADR 0008).

    uv run python scripts/check_image.py IMAGE [--sandbox]

Lists every file in the image's /app tree (docker export) and refuses eval/, scripts/, tests/ and fixtures/.
Requires the built review screen (web/dist) and refuses its sources, node_modules and source maps (ADR 0026).
Also refuses declared volumes, so nothing from the repository can be mounted over /app by default.
--sandbox checks the sandbox ERP image instead (RC1-873): same refusals, plus no harbor/ code, and its own
required files in place of the review screen.
"""

import json
import subprocess
import sys
import tarfile

FORBIDDEN_DIRS = ("app/eval/", "app/scripts/", "app/tests/", "app/fixtures/", "app/web/src/", "app/web/node_modules/",
                  "app/web/test-fixtures/")
FORBIDDEN_FILES = ("render_fixtures.py", "gen_extraction_gold.py", "spike.py")
REQUIRED = ("app/harbor/api/app.py", "app/reference/v1/MANIFEST.json", "app/migrations/0001_intake.sql",
            "app/web/dist/index.html")
SANDBOX_FORBIDDEN_DIRS = FORBIDDEN_DIRS + ("app/harbor/", "app/web/", "app/migrations/")
SANDBOX_REQUIRED = ("app/sandbox_erp/app.py", "app/sandbox_erp/seed.py", "app/reference/v1/MANIFEST.json")


def main(image: str, *, sandbox: bool = False) -> int:
    forbidden_dirs = SANDBOX_FORBIDDEN_DIRS if sandbox else FORBIDDEN_DIRS
    required = SANDBOX_REQUIRED if sandbox else REQUIRED
    inspect = json.loads(subprocess.run(["docker", "image", "inspect", image], check=True, capture_output=True,
                                        text=True).stdout)[0]
    problems = [f"declared volume {v}" for v in (inspect["Config"].get("Volumes") or {})]
    container = subprocess.run(["docker", "create", image], check=True, capture_output=True,
                               text=True).stdout.strip()
    try:
        export = subprocess.Popen(["docker", "export", container], stdout=subprocess.PIPE)
        with tarfile.open(fileobj=export.stdout, mode="r|") as tar:
            names = [m.name.lstrip("./") for m in tar]
        export.wait()
    finally:
        subprocess.run(["docker", "rm", container], check=True, capture_output=True)
    app = [n for n in names if n.startswith("app/") and not n.startswith("app/.venv/")]
    problems += [n for n in app if n.startswith(forbidden_dirs) or n.rsplit("/", 1)[-1] in FORBIDDEN_FILES
                 or n.endswith(".map")]
    if not sandbox and not any(n.startswith("app/web/dist/assets/pdf.worker") for n in app):
        problems.append("missing the bundled pdf.js worker under app/web/dist/assets/")
    problems += [f"missing {r}" for r in required if r not in names]
    if problems:
        print("image check FAILED:\n  " + "\n  ".join(problems))
        return 1
    print(f"image check passed: {len(app)} application files, no eval/, scripts/, tests/ or fixtures/")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sandbox="--sandbox" in sys.argv[2:]))
