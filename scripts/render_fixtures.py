"""Render canonical cases into customer-facing documents and freeze the split manifests.

Reads eval/canonical/*.json (expected answers plus the authored source content) and writes only the documents a
customer would send into fixtures/<case_id>/: text-based PDF purchase orders, .xlsx files on the published order
template, and .eml messages. It also writes fixtures/templates/harbor-order-template.xlsx and the dev and
held-out manifests in eval/manifests/, which pin every canonical case and artifact by SHA-256.

Rendering is byte-for-byte deterministic. `--check` renders into a temporary folder and fails if anything differs
from the committed copies, so a hand edit or a silently changed fixture is caught in CI.
"""

import argparse
import filecmp
import io
import json
import re
import sys
import tempfile
import zipfile
from datetime import date, datetime
from decimal import Decimal
from email.message import EmailMessage
from email.policy import SMTP
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Font
from reportlab.lib.pagesizes import LETTER
from reportlab.pdfgen.canvas import Canvas

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from harbor.hashing import sha256_file, sha256_json  # noqa: E402

CANONICAL = ROOT / "eval" / "canonical"
MANIFESTS = ROOT / "eval" / "manifests"
FIXTURES = ROOT / "fixtures"
FROZEN = "2026-12-08"
FROZEN_BY_SPLIT = {"dev": FROZEN, "heldout": FROZEN, "heldout-2": "2026-12-12",   # heldout-2: RC1-783, ADR 0034 rev 4
                   "heldout-3": "2026-12-13",   # RC1-809, ADR 0041; frozen at the annotation review d0ac1be
                   "heldout-4": "2026-12-13"}   # RC1-815, ADR 0045
TEMPLATE_COLUMNS = [
    ("customer_reference", "Customer Reference", 20),
    ("po_number", "PO Number", 14),
    ("ship_to_reference", "Ship-To Reference", 18),
    ("requested_date", "Requested Date", 15),
    ("customer_item_reference", "Customer Item Reference", 24),
    ("description", "Description", 36),
    ("quantity", "Quantity", 10),
    ("unit", "Unit", 10),
    ("quoted_unit_price", "Quoted Unit Price", 17),
    ("currency", "Currency", 10),
]
FIXED_ZIP_TIME = (2026, 12, 8, 0, 0, 0)
SYNTHETIC_NOTE = "SYNTHETIC DEMO DOCUMENT - fictional organizations, products and prices."


# ---------- PDF purchase orders ----------

def _money(text: str) -> str:
    return f"${Decimal(text):,.2f}"


def _pdf_canvas(buf: io.BytesIO, title: str) -> Canvas:
    c = Canvas(buf, pagesize=LETTER, invariant=1, pageCompression=0)
    c.setTitle(title)
    c.setAuthor("Synthetic fixture")
    c.setCreator("order-intake-desk scripts/render_fixtures.py")
    return c


def _block(c: Canvas, x: float, y: float, heading: str, lines: list[str], size: int = 9) -> float:
    c.setFont("Helvetica-Bold", size)
    c.drawString(x, y, heading)
    c.setFont("Helvetica", size)
    for line in lines:
        y -= size + 3
        c.drawString(x, y, line)
    return y


def render_po_standard(src: dict) -> bytes:
    buf = io.BytesIO()
    c = _pdf_canvas(buf, f"Purchase Order {src['po_number']}")
    c.setFont("Helvetica-Bold", 15)
    c.drawString(54, 740, src["buyer"]["name"])
    c.setFont("Helvetica-Bold", 13)
    c.drawRightString(558, 740, "PURCHASE ORDER")
    c.setFont("Helvetica", 9)
    meta = [f"PO Number: {src['po_number']}", f"PO Date: {src['po_date']}",
            f"Account: {src['buyer']['account_number']}"]
    if src.get("requested_date"):
        meta.append(f"Requested Delivery: {src['requested_date']}")
    for i, line in enumerate(meta):
        c.drawRightString(558, 724 - i * 12, line)
    _block(c, 54, 680, "Vendor", src["vendor"])
    _block(c, 230, 680, "Ship To", src["ship_to"])
    _block(c, 406, 680, "Bill To", src["bill_to"])

    cols = [(54, "Item #"), (114, "Description"), (350, "Qty"), (385, "Unit"), (450, "Unit Price"), (520, "Amount")]
    y = 590
    c.setFont("Helvetica-Bold", 9)
    for x, label in cols:
        c.drawString(x, y, label)
    c.line(54, y - 4, 558, y - 4)
    c.setFont("Helvetica", 9)
    for line in src["lines"]:
        y -= 16
        c.drawString(54, y, line["item"])
        c.drawString(114, y, line["description"])
        c.drawRightString(370, y, line["qty"])
        c.drawString(385, y, line["unit"])
        c.drawRightString(500, y, _money(line["unit_price"]))
        c.drawRightString(558, y, _money(line["amount"]))
    c.line(54, y - 6, 558, y - 6)
    y -= 22
    total = Decimal(src["stated_subtotal"])
    c.drawRightString(500, y, "Subtotal")
    c.drawRightString(558, y, _money(src["stated_subtotal"]))
    for charge in src["charges"]:
        y -= 13
        total += Decimal(charge["amount"])
        c.drawRightString(500, y, charge["label"])
        c.drawRightString(558, y, _money(charge["amount"]))
    y -= 15
    c.setFont("Helvetica-Bold", 9)
    c.drawRightString(500, y, "Total")
    c.drawRightString(558, y, _money(str(total)))
    c.setFont("Helvetica", 9)
    if src.get("notes"):
        y -= 30
        c.drawString(54, y, f"Notes: {src['notes']}")
    c.drawString(54, 110, f"Authorized by: {src['buyer']['contact']}")
    c.setFont("Helvetica-Oblique", 7)
    c.drawString(54, 60, SYNTHETIC_NOTE)
    c.showPage()
    c.save()
    return buf.getvalue()


def render_po_compact(src: dict) -> bytes:
    """Held-out layout: different header placement, column order and labels from po-standard."""
    if "pages" in src:
        return render_po_compact_paged(src)
    buf = io.BytesIO()
    c = _pdf_canvas(buf, f"PO {src['po_number']}")
    c.setFont("Helvetica-Bold", 12)
    c.drawString(54, 744, f"Purchase Order No. {src['po_number']}")
    c.setFont("Helvetica", 9)
    c.drawString(54, 730, f"Issued {src['po_date']} by {src['buyer']['name']} (acct {src['buyer']['account_number']})")
    if src.get("requested_date"):
        c.drawString(54, 718, f"Please deliver by {src['requested_date']}")
    _block(c, 330, 744, "Deliver to:", src["ship_to"])
    _block(c, 54, 690, "Supplier:", src["vendor"])

    cols = [(54, "Ln"), (78, "Qty"), (112, "UOM"), (160, "Catalog No."), (230, "Item"), (470, "Price"), (520, "Ext.")]
    y = 600
    c.setFont("Helvetica-Bold", 8)
    for x, label in cols:
        c.drawString(x, y, label)
    c.setFont("Helvetica", 8)
    for line in src["lines"]:
        y -= 14
        c.drawString(54, y, line["ref"])
        c.drawRightString(100, y, line["qty"])
        c.drawString(112, y, line["unit"])
        c.drawString(160, y, line["item"])
        c.drawString(230, y, line["description"])
        c.drawRightString(505, y, line["unit_price"])
        c.drawRightString(558, y, line["amount"])
    y -= 24
    c.setFont("Helvetica-Bold", 8)
    c.drawString(380, y, "Merchandise total (USD)")
    c.drawRightString(558, y, src["stated_subtotal"])
    c.setFont("Helvetica", 8)
    c.drawString(54, 120, f"Requisitioner: {src['buyer']['contact']}")
    c.setFont("Helvetica-Oblique", 7)
    c.drawString(54, 60, SYNTHETIC_NOTE)
    c.showPage()
    c.save()
    return buf.getvalue()


COMPACT_COLS = [(54, "Ln"), (78, "Qty"), (112, "UOM"), (160, "Catalog No."), (230, "Item"), (470, "Price"),
                (520, "Ext.")]


def _compact_table_header(c: Canvas, y: float) -> None:
    c.setFont("Helvetica-Bold", 8)
    for x, label in COMPACT_COLS:
        c.drawString(x, y, label)
    c.setFont("Helvetica", 8)


def _compact_footer(c: Canvas, src: dict, page: int, pages: int) -> None:
    c.setFont("Helvetica", 7)
    c.drawRightString(558, 40, f"PO {src['po_number']} - page {page} of {pages}")
    c.setFont("Helvetica-Oblique", 7)
    c.drawString(54, 60, SYNTHETIC_NOTE)


def render_po_compact_paged(src: dict) -> bytes:
    """po-compact over several pages (RC1-783, ADR 0034 rev 4 D1/D3): the same header, columns and labels, with the
    line table continued under a repeated header, then charges, notes and an optional terms page. Used only when a
    source sets `pages` (lines per page), so the seed case LF-05 renders exactly as before."""
    buf = io.BytesIO()
    c = _pdf_canvas(buf, f"PO {src['po_number']}")
    per_page = src["pages"]
    terms = src.get("terms") or []
    total_pages = len(per_page) + (1 if terms else 0)
    lines = iter(src["lines"])
    for page, count in enumerate(per_page, start=1):
        if page == 1:
            c.setFont("Helvetica-Bold", 12)
            c.drawString(54, 744, f"Purchase Order No. {src['po_number']}")
            c.setFont("Helvetica", 9)
            c.drawString(54, 730, f"Issued {src['po_date']} by {src['buyer']['name']} "
                                  f"(acct {src['buyer']['account_number']})")
            if src.get("requested_line"):   # heldout-3: the delivery line as the customer wrote it
                c.drawString(54, 718, src["requested_line"])
            elif src.get("requested_date") and not src.get("requested_in_notes"):   # heldout-4: a date in the notes
                c.drawString(54, 718, f"Please deliver by {src['requested_date']}")
            _block(c, 330, 744, "Deliver to:", src["ship_to"])
            _block(c, 54, 690, "Supplier:", src["vendor"])
            y = 600
        else:
            c.setFont("Helvetica-Bold", 10)
            c.drawString(54, 744, f"Purchase Order No. {src['po_number']} (continued)")
            y = 712
        _compact_table_header(c, y)
        for _ in range(count):
            line = next(lines)
            y -= 14
            c.drawString(54, y, line["ref"])
            c.drawRightString(100, y, line["qty"])
            c.drawString(112, y, line["unit"])
            c.drawString(160, y, line["item"])
            c.drawString(230, y, line["description"])
            c.drawRightString(505, y, line["unit_price"])
            c.drawRightString(558, y, line["amount"])
        if page < len(per_page):
            c.drawString(54, y - 18, "Continued on next page")
        else:
            y -= 24
            c.setFont("Helvetica-Bold", 8)
            c.drawString(380, y, "Merchandise total (USD)")
            c.drawRightString(558, y, src["stated_subtotal"])
            c.setFont("Helvetica", 8)
            total = Decimal(src["stated_subtotal"])
            for charge in src.get("charges") or []:
                y -= 12
                total += Decimal(charge["amount"])
                c.drawString(380, y, charge["label"])
                c.drawRightString(558, y, charge["amount"])
            if src.get("charges"):
                y -= 14
                c.setFont("Helvetica-Bold", 8)
                c.drawString(380, y, "Order total (USD)")
                c.drawRightString(558, y, f"{total:.2f}")
                c.setFont("Helvetica", 8)
            if src.get("notes"):
                y -= 28
                c.drawString(54, y, f"Notes: {src['notes']}")
            c.drawString(54, 120, f"Requisitioner: {src['buyer']['contact']}")
        _compact_footer(c, src, page, total_pages)
        c.showPage()
    if terms:
        c.setFont("Helvetica-Bold", 10)
        c.drawString(54, 744, f"Purchase Order No. {src['po_number']}: terms and conditions")
        c.setFont("Helvetica", 8)
        y = 720
        for i, para in enumerate(terms, start=1):
            c.drawString(54, y, f"{i}. {para}")
            y -= 14
        _compact_footer(c, src, total_pages, total_pages)
        c.showPage()
    c.save()
    return buf.getvalue()


# ---------- Spreadsheets ----------

def _stable_zip(data: bytes) -> bytes:
    """Rewrite an .xlsx with fixed member timestamps so its bytes do not depend on when it was rendered."""
    src = zipfile.ZipFile(io.BytesIO(data))
    out = io.BytesIO()
    # Stored, not deflated: compressed bytes can differ between zlib builds (macOS vs the Linux CI runner).
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as dst:
        for info in src.infolist():
            fixed = zipfile.ZipInfo(info.filename, date_time=FIXED_ZIP_TIME)
            fixed.compress_type = zipfile.ZIP_STORED
            fixed.external_attr = info.external_attr
            body = src.read(info.filename)
            if info.filename == "docProps/core.xml":  # openpyxl stamps the save time here; pin it
                body = re.sub(rb"(<dcterms:modified[^>]*>)[^<]*", rb"\g<1>2026-12-08T00:00:00Z", body)
            dst.writestr(fixed, body)
    return out.getvalue()


def _workbook() -> Workbook:
    wb = Workbook()
    wb.properties.creator = "Synthetic fixture"
    wb.properties.created = datetime(2026, 12, 8)
    wb.properties.modified = datetime(2026, 12, 8)
    ws = wb.active
    ws.title = "Order"
    for col, (_, header, width) in enumerate(TEMPLATE_COLUMNS, start=1):
        cell = ws.cell(row=1, column=col, value=header)
        cell.font = Font(bold=True)
        ws.column_dimensions[cell.column_letter].width = width
    return wb


def _save(wb: Workbook) -> bytes:
    buf = io.BytesIO()
    wb.save(buf)
    return _stable_zip(buf.getvalue())


def render_template() -> bytes:
    return _save(_workbook())


def render_xlsx(src: dict) -> bytes:
    wb = _workbook()
    ws = wb["Order"]
    for r, row in enumerate(src["rows"], start=2):
        for col, (key, _, _) in enumerate(TEMPLATE_COLUMNS, start=1):
            value = row.get(key)
            cell = ws.cell(row=r, column=col)
            if value in (None, ""):
                continue
            if key == "requested_date":
                cell.value = date.fromisoformat(value)
                cell.number_format = "yyyy-mm-dd"
            elif key == "quantity":
                cell.value = value if value.startswith("=") else int(value)
            elif key == "quoted_unit_price":
                cell.value = float(Decimal(value))  # how a real workbook stores it; parsers must not trust floats
                cell.number_format = "0.00##"
            else:
                cell.value = value
                cell.number_format = "@"  # text, so leading zeros survive
    return _save(wb)


# ---------- Email ----------

def render_eml(message: dict) -> bytes:
    msg = EmailMessage()
    msg["From"] = message["from"]
    msg["To"] = message["to"]
    msg["Subject"] = message["subject"]
    msg["Date"] = message["date"]
    msg["Message-ID"] = message["message_id"]
    msg["X-Synthetic-Fixture"] = "true"
    msg.set_content(message["body"])
    return msg.as_bytes(policy=SMTP)


# ---------- Orchestration ----------

def artifacts_for(case: dict) -> dict[str, bytes]:
    src, layout = case["source"], case["layout"]
    if case["format"] == "pdf":
        render = {"po-standard": render_po_standard, "po-compact": render_po_compact}[layout]
        return {f"{src['po_number']}.pdf": render(src)}
    if case["format"] == "xlsx":
        return {f"CVUSD-PO-{src['rows'][0]['po_number']}.xlsx": render_xlsx(src)}
    if case["format"] == "eml":
        return {f"message-{i}.eml": render_eml(m) for i, m in enumerate(src["messages"], start=1)}
    raise ValueError(f"unknown format {case['format']}")


MEDIA = {".pdf": "application/pdf", ".eml": "message/rfc822",
         ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}


def build(fixtures: Path, manifests: Path) -> None:
    cases = [json.loads(p.read_text()) for p in sorted(CANONICAL.glob("*.json"))]
    (fixtures / "templates").mkdir(parents=True, exist_ok=True)
    (fixtures / "templates" / "harbor-order-template.xlsx").write_bytes(render_template())
    ref_manifest = sha256_file(ROOT / "reference" / "v1" / "MANIFEST.json")
    splits: dict[str, list[dict]] = {split: [] for split in FROZEN_BY_SPLIT}
    for case in cases:
        folder = fixtures / case["case_id"]
        folder.mkdir(parents=True, exist_ok=True)
        entries = []
        for name, data in artifacts_for(case).items():
            (folder / name).write_bytes(data)
            entries.append({"path": f"fixtures/{case['case_id']}/{name}", "sha256": sha256_file(folder / name),
                            "media_type": MEDIA[Path(name).suffix]})
        splits[case["split"]].append({
            "case_id": case["case_id"], "customer_id": case["customer_id"], "format": case["format"],
            "layout": case["layout"], "alias_families": case["alias_families"], "categories": case["categories"],
            "canonical_path": f"eval/canonical/{case['case_id']}.json", "canonical_sha256": sha256_json(case),
            "artifacts": entries})
    layouts = {s: {c["layout"] for c in v} for s, v in splits.items()}
    families = {s: {f for c in v for f in c["alias_families"]} for s, v in splits.items()}
    manifests.mkdir(parents=True, exist_ok=True)
    for split, entries in splits.items():
        if not entries:
            continue
        held = split if split.startswith("heldout-") else "heldout"   # dev and heldout keep their frozen bytes
        doc = {
            "manifest_version": "1", "split": split, "frozen": FROZEN_BY_SPLIT[split], "synthetic": True,
            "reference_version": "v1", "reference_manifest_sha256": ref_manifest,
            "layouts": sorted(layouts[split]), "alias_families": sorted(families[split]),
            "held_out_layouts": sorted(layouts[held] - layouts["dev"]),
            "held_out_alias_families": sorted(families[held] - families["dev"]),
            "case_count": len(entries), "cases": entries,
        }
        (manifests / f"{split}.json").write_text(json.dumps(doc, indent=2) + "\n")


def _diff(a: Path, b: Path) -> list[str]:
    cmp = filecmp.dircmp(a, b)
    out = [f"{a.name}/{n}" for n in cmp.left_only + cmp.right_only + cmp.diff_files + cmp.funny_files]
    for sub in cmp.common_dirs:
        out += _diff(a / sub, b / sub)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--check", action="store_true", help="fail if committed fixtures or manifests are stale")
    args = ap.parse_args()
    if not args.check:
        build(FIXTURES, MANIFESTS)
        return 0
    with tempfile.TemporaryDirectory() as tmp:
        build(Path(tmp) / "fixtures", Path(tmp) / "manifests")
        stale = _diff(FIXTURES, Path(tmp) / "fixtures") + _diff(MANIFESTS, Path(tmp) / "manifests")
    if stale:
        print("stale fixtures or manifests: " + ", ".join(stale) + "; run scripts/render_fixtures.py", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
