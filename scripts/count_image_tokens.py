"""Text vs page images, input side only (RC1-754, ADR 0033 section 9). No model spend.

The extractor sends each PDF as parsed text segments. This counts what the same request would cost on the input
side if it sent the pages as images instead, or as well. It uses the token-counting endpoint, which is free. Output
and quality effects need real calls, so they are not measured here (paid run P2 was not approved).

Two variants per development PDF, each against the current text request:
- **images only:** every page as a PNG, no text segments. The evidence check cites segment ids, so this would
  also break evidence verification; it is the cost lower bound of a vision-only extractor.
- **text + images:** the current request plus the page images.

Pages are rendered so the long edge is 1,568 px, the size Anthropic recommends as the largest that is not
downscaled.

    uv run python scripts/count_image_tokens.py          # writes eval/results/cost/image-tokens.json
"""

import base64
import io
import json
import sys
from decimal import Decimal
from pathlib import Path

import anthropic
import pypdfium2

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from harbor.cost import load_budget  # noqa: E402
from harbor.extraction.prompt import SYSTEM_PROMPT, user_message  # noqa: E402
from harbor.extraction.schema import json_schema  # noqa: E402
from harbor.parsing import parse_artifact  # noqa: E402

FIXTURES = ROOT / "fixtures"
OUT = ROOT / "eval" / "results" / "cost" / "image-tokens.json"
LONG_EDGE = 1568
DEV_PDFS = ("LF-01", "LF-02", "LF-03", "LF-04")


def page_images(pdf: Path) -> list[str]:
    doc = pypdfium2.PdfDocument(str(pdf))
    out = []
    for page in doc:
        w, h = page.get_size()
        image = page.render(scale=LONG_EDGE / max(w, h)).to_pil()
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        out.append(base64.b64encode(buf.getvalue()).decode())
    return out


def request(model: str, effort: str, content) -> dict:
    return {"model": model, "messages": [{"role": "user", "content": content}], "thinking": {"type": "adaptive"},
            "system": [{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
            "output_config": {"effort": effort, "format": {"type": "json_schema", "schema": json_schema()}}}


def main() -> None:
    budget = load_budget()
    conf = budget.doc["calls"]["extraction"]
    model, effort = conf["model"], conf["effort"]
    rate = budget.prices.rates(model, 0)["input"]
    client = anthropic.Anthropic(max_retries=2)
    rows = []
    for case in DEV_PDFS:
        [pdf] = sorted((FIXTURES / case).glob("*.pdf"))
        doc = parse_artifact(pdf.read_bytes(), pdf.name)
        text = user_message(doc.render())
        images = [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": b}}
                  for b in page_images(pdf)]
        counts = {}
        for variant, content in (("text", text), ("images_only", images),
                                 ("text_and_images", [{"type": "text", "text": text}, *images])):
            counts[variant] = client.messages.count_tokens(**request(model, effort, content)).input_tokens
        rows.append({"case": case, "pages": len(images), **counts})
        print(case, counts)
    total = {v: sum(r[v] for r in rows) for v in ("text", "images_only", "text_and_images")}
    result = {"model": model, "effort": effort, "price_table_version": budget.prices.version,
              "input_rate_per_mtok": str(rate), "long_edge_px": LONG_EDGE, "cases": rows, "total": total,
              "delta_usd_per_intake": {
                  v: str((Decimal(total[v] - total["text"]) / len(rows) * rate / 1_000_000).quantize(
                      Decimal("0.000001")))
                  for v in ("images_only", "text_and_images")}}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result["total"]), result["delta_usd_per_intake"])


if __name__ == "__main__":
    main()
