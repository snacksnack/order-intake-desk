"""The heldout-3 firewall check (RC1-809, ADR 0041 decision 3; inventory section 5). Run once, before the freeze.

Looks for every edge phrase of eval/heldout/phrases-heldout-3.md, and every informal name on its own, in the
application code, the tests, the ADRs and the heldout-2 sources. A hit means the phrase, or the rule written for it,
could have been shaped by text the builder had seen. It prints only phrase IDs and the paths that contain them,
never the text around a hit, so running it reveals nothing of the closed files.

Two matches per phrase: verbatim, and normalized (lowercase, whitespace collapsed, curly quotes straightened).

    uv run python scripts/heldout_3_firewall.py           # print hits; exit 1 if a used phrase has a verbatim hit
    uv run python scripts/heldout_3_firewall.py --json    # the same, as JSON (the annotation pack embeds it)
"""

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from scripts.gen_heldout_3 import INFORMAL_KEYS, REJECTED, P  # noqa: E402

HELDOUT_2_IDS = [f"{p}-{n}" for p in ("LF", "DG") for n in range(101, 141)]


def searched() -> dict[str, list[Path]]:
    """The places the check reads, by area."""
    return {
        "harbor/": sorted((ROOT / "harbor").rglob("*.py")),
        "tests/": sorted(p for p in (ROOT / "tests").rglob("*") if p.is_file() and p.suffix in (".py", ".yaml")),
        "docs/adr/": sorted((ROOT / "docs" / "adr").glob("*.md")),
        "heldout-2 sources": (
            [ROOT / "scripts" / "gen_heldout_2.py", ROOT / "scripts" / "heldout_2_review.py",
             ROOT / "docs" / "rc1-783-annotation-pack.md", ROOT / "docs" / "heldout-2-report.md",
             ROOT / "eval" / "manifests" / "heldout-2.json"]
            + [ROOT / "eval" / "canonical" / f"{cid}.json" for cid in HELDOUT_2_IDS]
            + sorted((ROOT / "eval" / "extraction" / "heldout-2").glob("*.json"))
            + [p for cid in HELDOUT_2_IDS for p in sorted((ROOT / "fixtures" / cid).glob("*.eml"))]),
    }


def norm(text: str) -> str:
    text = text.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    return re.sub(r"\s+", " ", text).lower()


def run() -> dict:
    areas = searched()
    texts = {p: p.read_text(errors="replace") for paths in areas.values() for p in paths}
    # JSON-escaped copies too, so a phrase stored inside a JSON string (with \" or ×) is still found.
    escaped = {p: json.loads(json.dumps(t)) for p, t in texts.items()}
    normed = {p: norm(t) for p, t in texts.items()}
    hits = {}
    for key, phrase in P.items():
        verbatim = sorted({str(p.relative_to(ROOT)) for p in texts if phrase in texts[p] or phrase in escaped[p]})
        loose = sorted({str(p.relative_to(ROOT)) for p in normed if norm(phrase) in normed[p]})
        if verbatim or loose:
            hits[key] = {"verbatim": verbatim, "normalized": [x for x in loose if x not in verbatim]}
    used = [k for k in P if not k.startswith("G") or k in INFORMAL_KEYS]
    return {"phrases": len(P), "used": len(used), "files_read": {a: len(v) for a, v in areas.items()},
            "hits": hits, "used_with_verbatim_hit": [k for k in used if hits.get(k, {}).get("verbatim")],
            "rejected": sorted(REJECTED)}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    result = run()
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(f"{result['phrases']} phrases ({result['used']} used); files read: {result['files_read']}")
        for key, h in result["hits"].items():
            print(f"{key}: verbatim {h['verbatim'] or '-'}; normalized only {h['normalized'] or '-'}")
        print(f"used phrases with a verbatim hit: {result['used_with_verbatim_hit'] or 'none'}")
    return 1 if result["used_with_verbatim_hit"] else 0


if __name__ == "__main__":
    sys.exit(main())
