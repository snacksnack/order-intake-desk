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


# --- a model can never approve or reach the submission path (RC1-747, ADR 0019, PRD 14) ------------------------------

APPROVAL_PATH = {"harbor.approval", "harbor.submission", "harbor.submission_jobs", "harbor.erp",
                 "harbor.submit_worker"}


def _harbor_imports(path) -> set[str]:
    found = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            found |= {a.name for a in node.names if a.name.startswith("harbor")}
        elif isinstance(node, ast.ImportFrom) and (node.module or "").startswith("harbor"):
            found.add(node.module)
            found |= {f"{node.module}.{a.name}" for a in node.names}
    return found


def _module_file(name: str):
    base = ROOT.joinpath(*name.split("."))
    for candidate in (base.with_suffix(".py"), base / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


def reachable_from(start: set[str]) -> set[str]:
    seen, todo = set(), list(start)
    while todo:
        name = todo.pop()
        path = _module_file(name)
        if name in seen or path is None:
            continue
        seen.add(name)
        todo += sorted(_harbor_imports(path))
    return seen


def test_the_model_path_cannot_reach_approval_or_submission():
    model_side = {f"harbor.extraction.{p.stem}" for p in (ROOT / "harbor" / "extraction").glob("*.py")}
    assert len(model_side) >= 3
    assert reachable_from(model_side) & APPROVAL_PATH == set()


def test_the_reachability_check_sees_the_approval_path():
    assert {"harbor.submission", "harbor.states"} <= reachable_from({"harbor.approval"})


def _imports_anthropic(path) -> bool:
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import) and any(a.name.split(".")[0] == "anthropic" for a in node.names):
            return True
        if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "anthropic":
            return True
    return False


def test_no_model_is_on_the_submission_path():
    """RC1-748: the submit worker reaches no extraction module, no model spend ledger, not the extraction worker, and
    no file on its path imports the model SDK."""
    path = reachable_from({"harbor.submit_worker"})
    assert {"harbor.submit_worker", "harbor.erp", "harbor.submission_jobs", "harbor.states"} <= path
    model_side = {m for m in path if m.startswith("harbor.extraction")} | (path & {"harbor.worker", "harbor.spend",
                                                                                    "harbor.cost"})
    assert model_side == set()
    assert [m for m in path if _imports_anthropic(_module_file(m))] == []


def test_the_sdk_check_sees_the_extraction_worker():
    assert _imports_anthropic(_module_file("harbor.worker"))
