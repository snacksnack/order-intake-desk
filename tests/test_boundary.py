"""Application code cannot read expected answers (RC1-740, PRD 17.1, ADR 0008).

Every Python file outside the excluded folders is application code, whether or not it sits in a package. None of
it may import from, or name a path inside, eval/ (canonical expected orders, annotations and split manifests).
Rendered customer-facing documents in fixtures/ are allowed: they are what a customer would send.
"""

import ast

from tests.conftest import ROOT

NOT_APP = {"tests", "scripts", "eval", "fixtures", "reference", "docs", "config", ".venv", ".git"}


def app_files():
    return sorted(p for p in ROOT.rglob("*.py") if p.relative_to(ROOT).parts[0] not in NOT_APP)


def violations(source: str) -> list[str]:
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found += [a.name for a in node.names if a.name.split(".")[0] in {"eval", "scripts", "tests"}]
        elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] in {"eval", "scripts", "tests"}:
            found.append(node.module or "")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value.replace("\\", "/")
            if "eval/" in text or "manifests/" in text or "canonical/" in text or text in {"eval", "canonical"}:
                found.append(repr(node.value))
    return found


def test_scan_covers_the_application():
    names = {str(p.relative_to(ROOT)) for p in app_files()}
    assert {"harbor/reference.py", "harbor/money.py", "harbor/cost.py"} <= names
    assert not any(n.startswith(("tests/", "scripts/")) for n in names)


def test_application_code_cannot_reach_expected_answers():
    """A static regression guard, not proof: it cannot see paths built at runtime, and it says nothing about
    what a deployed image contains. ADR 0008 adds the packaging requirement that closes that gap."""
    problems = []
    for path in app_files():
        problems += [f"{path.relative_to(ROOT)}: {v}" for v in violations(path.read_text())]
    assert problems == []


def test_the_check_catches_a_leak():
    assert violations("from eval import answers")
    assert violations("open('eval/canonical/LF-01.json')")
    assert violations("import pathlib\nROOT / 'eval' / 'manifests/dev.json'")
    assert not violations("open('fixtures/LF-01/WM-PO-24-0187.pdf')")
