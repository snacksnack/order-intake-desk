"""A law-firm purchase order made for one browser test, and the extraction a stub returns for it. No model call.

Each test needs its own PO and bytes: identical bytes are a repeat delivery and a reused PO links cases (RC1-745)."""

import io
import uuid

from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from tests.test_extraction import F, ev, payload

SHIP = "200 Wharf Street, Suite 1400, Port Calder, MA 01999"
COLUMNS = (54, 114, 365, 385, 472, 526)   # Item, Description, Qty, Unit, Unit Price, Amount


def po_number() -> str:
    return f"WM-PO-{uuid.uuid4().hex[:8].upper()}"


def make_pdf(po: str, ref: str | None = None, note: str | None = None) -> bytes:
    """`ref` makes the bytes unique; the contract fixtures pass a fixed one so the bytes (and hash) are stable. `note`
    adds one line of buyer text under the subtotal (RC1-805: delivery timing the extraction does not read)."""
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=letter, invariant=1)
    c.setTitle("Purchase order")
    h = letter[1]

    def row(y, cells, font="Helvetica", size=9):
        c.setFont(font, size)
        for x, text in zip(COLUMNS, cells, strict=False):
            if text:
                c.drawString(x, h - y, text)

    c.setFont("Helvetica-Bold", 14)
    c.drawString(54, h - 52, "Whitlock & Marsh LLP")
    c.setFont("Helvetica", 9)
    c.drawString(400, h - 68, f"PO Number: {po}")
    c.drawString(400, h - 80, "Account: WM-20417")
    c.drawString(54, h - 110, f"Ship to: {SHIP}")
    row(150, ("Item #", "Description", "Qty", "Unit", "Unit Price", "Amount"), "Helvetica-Bold")
    row(166, ("PAP-1001", "Copy paper, letter, 20 lb, white", "2", "carton", "$54.00", "$108.00"))
    row(182, ("PEN-2001", "Ballpoint pen, medium, blue, stick", "3", "box", "$9.60", "$28.80"))
    c.drawString(467, h - 204, "Subtotal")
    c.drawString(526, h - 204, "$136.80")
    if note:
        c.drawString(54, h - 240, note)
    c.setFont("Helvetica", 7)
    c.drawString(54, h - 730, f"SYNTHETIC DEMO DOCUMENT - fictional. Ref {ref or uuid.uuid4()}")
    c.showPage()
    c.save()
    return buf.getvalue()


def extraction(po: str, *, quantity_2: bool = False) -> dict:
    """What the stub extractor returns. Line 2's quantity is missed (`missing`, no citation) unless `quantity_2`."""
    def p(value, seg, quote=None):
        return F("present", value, [ev(seg, quote or value)])

    body = payload()
    body["instructions_in_document"] = []
    hdr = body["header"]
    hdr["buyer_name"] = p("Whitlock & Marsh LLP", "a1.p1.l1.c1")
    hdr["po_number"] = p(po, "a1.p1.l2.c1", f"PO Number: {po}")
    hdr["buyer_account"] = p("WM-20417", "a1.p1.l3.c1", "Account: WM-20417")
    hdr["ship_to"] = p(SHIP, "a1.p1.l4.c1", f"Ship to: {SHIP}")
    hdr["stated_subtotal"] = p("$136.80", "a1.p1.l8.c2")
    blank = {k: F() for k in ("line_ref", "item_code", "description", "quantity", "unit", "unit_price", "amount")}

    def line(n, code, desc, qty, unit, price, amount):
        seg = f"a1.p1.l{n}"
        return {**blank, "item_code": p(code, f"{seg}.c1"), "description": p(desc, f"{seg}.c2"),
                "quantity": p(qty, f"{seg}.c3") if qty else F(), "unit": p(unit, f"{seg}.c4"),
                "unit_price": p(price, f"{seg}.c5"), "amount": p(amount, f"{seg}.c6")}

    body["lines"] = [line(6, "PAP-1001", "Copy paper, letter, 20 lb, white", "2", "carton", "$54.00", "$108.00"),
                     line(7, "PEN-2001", "Ballpoint pen, medium, blue, stick", "3" if quantity_2 else None, "box",
                          "$9.60", "$28.80")]
    return body
