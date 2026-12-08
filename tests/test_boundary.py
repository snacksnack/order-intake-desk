"""Application code cannot read expected answers (RC1-740, PRD 17.1).

Every top-level Python package except tests and scripts is application code. None of it may import from, or name
a path inside, eval/ (canonical expected orders, annotations and split manifests). Rendered customer-facing
documents in fixtures/ are allowed: they are what a customer would send.
"""

import ast

from tests.conftest import ROOT

NOT_APP = {"tests", "scripts", "eval", "fixtures", "reference", "docs", "config"}


def app_packages():
    return [p for p in ROOT.iterdir() if p.is_dir() and (p / "__init__.py").exists() and p.name not in NOT_APP]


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


def test_app_packages_exist():
    assert "harbor" in {p.name for p in app_packages()}


def test_application_code_cannot_reach_expected_answers():
    problems = []
    for package in app_packages():
        for path in package.rglob("*.py"):
            problems += [f"{path.relative_to(ROOT)}: {v}" for v in violations(path.read_text())]
    assert problems == []


def test_the_check_catches_a_leak():
    assert violations("from eval import answers")
    assert violations("open('eval/canonical/LF-01.json')")
    assert violations("import pathlib\nROOT / 'eval' / 'manifests/dev.json'")
    assert not violations("open('fixtures/LF-01/WM-PO-24-0187.pdf')")
