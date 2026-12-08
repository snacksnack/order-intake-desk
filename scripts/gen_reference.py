"""Generate the bulk reference files for Harbor Office Supply (synthetic).

Writes reference/<version>/catalog.yaml, prices.yaml and inventory.yaml from the tables below. The output is
deterministic: `--check` regenerates into memory and fails if the committed files differ, so CI catches a hand
edit to a generated file. customers.yaml, customer_items.yaml and profile.yaml are hand-authored.

All companies, products, prices and stock levels are fictional.
"""

import argparse
import json
import random
import sys
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from harbor.reference import load_reference  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
VERSION = "v1"
INVENTORY_SEED = 740
INVENTORY_AS_OF = "2026-12-08T14:00:00Z"

# Customer discount off list price, applied per price unit and rounded half-up to the cent.
DISCOUNTS = {"CUS-1001": Decimal("0.10"), "CUS-1002": Decimal("0.15"), "CUS-1003": Decimal("0.05")}

# Contract prices that override the discount rule (customer, sku) -> price per price unit.
OVERRIDES = {
    ("CUS-1001", "PEN-2001"): "9.60",  # PRD 3.2 example: box of 12 blue pens at $9.60
}

# Stock deliberately low so later stories can exercise INSUFFICIENT_STOCK (sku -> base units on hand).
LOW_STOCK = {"TON-6002": 3, "GLV-7102": 4, "BND-4004": 5}


def p(sku, description, category, base_unit, packs, price_unit, list_price, *, status="active",
      aliases=(), replaced_by=None, fine_price=False, fractional=()):
    """One catalog row. packs maps unit -> base units and always includes the base unit itself."""
    packaging = [{"unit": base_unit, "base_units": 1}]
    packaging += [{"unit": u, "base_units": n} for u, n in packs.items()]
    for pack in packaging:
        if pack["unit"] in fractional:
            pack["allow_fractional"] = True
    row = {
        "sku": sku,
        "description": description,
        "category": category,
        "base_unit": base_unit,
        "packaging": packaging,
        "price_unit": price_unit,
        "list_price": list_price,
        "status": status,
    }
    if aliases:
        row["aliases"] = list(aliases)
    if replaced_by:
        row["replaced_by"] = replaced_by
    if fine_price:
        row["fine_price"] = True
    return row


CATALOG = [
    # Copy paper: sold by the ream, priced by the carton of 10 (PRD 3.2).
    p("PAP-1001", "Copy paper, letter 8.5x11, 20 lb, 92 bright, white", "paper", "ream", {"carton": 10}, "carton", "60.00",
      aliases=["copy paper letter white 20lb"]),
    p("PAP-1002", "Copy paper, letter 8.5x11, 24 lb, 96 bright, white", "paper", "ream", {"carton": 10}, "carton", "72.00"),
    p("PAP-1003", "Copy paper, legal 8.5x14, 20 lb, white", "paper", "ream", {"carton": 10}, "carton", "78.00"),
    p("PAP-1004", "Copy paper, ledger 11x17, 20 lb, white", "paper", "ream", {"carton": 5}, "carton", "64.00"),
    p("PAP-1005", "Copy paper, letter 8.5x11, 20 lb, 30% recycled, white", "paper", "ream", {"carton": 10}, "carton", "66.00"),
    p("PAP-1006", "Copy paper, letter 8.5x11, 20 lb, pastel blue", "paper", "ream", {"carton": 10}, "carton", "79.00"),
    p("PAP-1007", "Copy paper, letter 8.5x11, 20 lb, canary yellow", "paper", "ream", {"carton": 10}, "carton", "79.00"),
    p("PAP-1008", "Copy paper, letter 8.5x11, 20 lb, pink", "paper", "ream", {"carton": 10}, "carton", "79.00"),
    p("PAP-1009", "Cardstock, letter 8.5x11, 65 lb, white", "paper", "pack", {"carton": 10}, "pack", "11.50"),
    p("PAP-1090", "Copy paper, letter 8.5x11, 20 lb, 88 bright, white", "paper", "ream", {"carton": 10}, "carton", "56.00",
      status="discontinued", replaced_by="PAP-1001"),
    # Pens: sold by the pen. "Box" means 12 for every pen; only PEN-2001 and PEN-2002 also have a case.
    p("PEN-2001", "Ballpoint pen, medium 1.0 mm, blue ink, stick", "writing", "pen", {"box": 12, "case": 144}, "box", "10.67"),
    p("PEN-2002", "Ballpoint pen, medium 1.0 mm, black ink, stick", "writing", "pen", {"box": 12, "case": 144}, "box", "10.67"),
    p("PEN-2003", "Ballpoint pen, medium 1.0 mm, red ink, stick", "writing", "pen", {"box": 12}, "box", "10.67"),
    p("PEN-2004", "Ballpoint pen, fine 0.7 mm, blue ink, stick", "writing", "pen", {"box": 12}, "box", "11.20"),
    p("PEN-2005", "Ballpoint pen, fine 0.7 mm, black ink, stick", "writing", "pen", {"box": 12}, "box", "11.20"),
    p("PEN-2006", "Gel pen, 0.7 mm, blue ink, retractable", "writing", "pen", {"box": 12}, "box", "18.90"),
    p("PEN-2007", "Gel pen, 0.7 mm, black ink, retractable", "writing", "pen", {"box": 12}, "box", "18.90"),
    p("PEN-2008", "Gel pen, 0.7 mm, red ink, retractable", "writing", "pen", {"box": 12}, "box", "18.90"),
    p("PEN-2009", "Ballpoint pen, medium 1.0 mm, blue ink, retractable", "writing", "pen", {"box": 12, "value pack": 36}, "box", "14.40"),
    p("PEN-2010", "Ballpoint pen, medium 1.0 mm, black ink, retractable", "writing", "pen", {"box": 12, "value pack": 36}, "box", "14.40"),
    p("PEN-2011", "Rollerball pen, 0.5 mm, blue ink, capped", "writing", "pen", {"box": 12}, "box", "22.80"),
    p("PEN-2012", "Felt-tip pen, fine, black ink", "writing", "pen", {"box": 12}, "box", "16.50"),
    p("PEN-2090", "Ballpoint pen, medium, blue ink, stick, classic barrel", "writing", "pen", {"box": 12}, "box", "9.90",
      status="discontinued", replaced_by="PEN-2001"),
    # Pencils
    p("PCL-2101", "Pencil, #2 HB, wood case, yellow, pre-sharpened", "writing", "pencil", {"dozen": 12, "classpack": 144}, "dozen", "3.60"),
    p("PCL-2102", "Mechanical pencil, 0.5 mm", "writing", "pencil", {"box": 12}, "box", "9.60"),
    p("PCL-2103", "Mechanical pencil, 0.7 mm", "writing", "pencil", {"box": 12}, "box", "9.60"),
    p("PCL-2104", "Colored pencils, 12-color set", "writing", "set", {"classpack": 24}, "set", "4.25"),
    # Markers and highlighters
    p("MKR-2201", "Dry-erase marker, chisel tip, black", "writing", "marker", {"box": 12}, "box", "14.40"),
    p("MKR-2202", "Dry-erase marker, chisel tip, assorted 4-color set", "writing", "set", {"case": 6}, "set", "5.80"),
    p("MKR-2203", "Permanent marker, fine tip, black", "writing", "marker", {"box": 12}, "box", "12.00"),
    p("MKR-2204", "Highlighter, chisel tip, yellow", "writing", "highlighter", {"box": 12}, "box", "9.00"),
    p("MKR-2205", "Highlighter, chisel tip, assorted 5-pack", "writing", "pack", {"case": 12}, "pack", "4.95"),
    p("MKR-2206", "Washable marker, broad, 8-color set", "school", "set", {"classpack": 24}, "set", "3.90"),
    # Notes and pads
    p("NTE-2301", "Sticky notes, 3x3 in, canary yellow, 100 sheets", "notes", "pad", {"pack": 12}, "pack", "11.40"),
    p("NTE-2302", "Sticky notes, 3x3 in, assorted pastels, 100 sheets", "notes", "pad", {"pack": 12}, "pack", "12.60"),
    p("NTE-2303", "Sticky notes, 4x6 in, lined, yellow", "notes", "pad", {"pack": 6}, "pack", "10.80"),
    p("NTE-2304", "Legal pad, 8.5x11.75 in, yellow, ruled, 50 sheets", "notes", "pad", {"dozen": 12}, "dozen", "16.80",
      aliases=["yellow legal pad"]),
    p("NTE-2305", "Junior legal pad, 5x8 in, white, ruled, 50 sheets", "notes", "pad", {"dozen": 12}, "dozen", "10.20"),
    p("NTE-2306", "Spiral notebook, college ruled, 70 sheets", "notes", "notebook", {"classpack": 24}, "notebook", "1.65"),
    # Filing
    p("FIL-3001", "File folder, letter, manila, 1/3-cut tab", "filing", "folder", {"box": 100}, "box", "14.50"),
    p("FIL-3002", "File folder, legal, manila, 1/3-cut tab", "filing", "folder", {"box": 100}, "box", "18.20"),
    p("FIL-3003", "Hanging file folder, letter, green, 1/5-cut tab", "filing", "folder", {"box": 25}, "box", "16.75"),
    p("FIL-3004", "Hanging file folder, legal, green, 1/5-cut tab", "filing", "folder", {"box": 25}, "box", "19.25"),
    p("FIL-3005", "Expanding file pocket, letter, 3.5 in expansion, redrope", "filing", "pocket", {"box": 10}, "box", "32.00"),
    p("FIL-3006", "Storage box, letter/legal, lift-off lid", "filing", "box", {"carton": 12}, "carton", "48.00"),
    p("FIL-3007", "Binder clip, small 3/4 in", "filing", "clip", {"box": 12}, "box", "1.80"),
    p("FIL-3008", "Binder clip, medium 1-1/4 in", "filing", "clip", {"box": 12}, "box", "2.60"),
    p("FIL-3009", "Binder clip, large 2 in", "filing", "clip", {"box": 12}, "box", "4.20"),
    p("FIL-3010", "Paper clips, #1 standard, box of 100", "filing", "box", {"pack": 10}, "pack", "6.50"),
    p("FIL-3090", "File folder, letter, manila, straight-cut tab", "filing", "folder", {"box": 100}, "box", "13.90",
      status="discontinued", replaced_by="FIL-3001"),
    # Binders and dividers
    p("BND-4001", "View binder, 1 in, round ring, white", "binders", "binder", {"case": 12}, "binder", "4.10"),
    p("BND-4002", "View binder, 1.5 in, round ring, white", "binders", "binder", {"case": 12}, "binder", "4.90"),
    p("BND-4003", "View binder, 2 in, D-ring, white", "binders", "binder", {"case": 12}, "binder", "6.40"),
    p("BND-4004", "View binder, 3 in, D-ring, white", "binders", "binder", {"case": 12}, "binder", "8.75"),
    p("BND-4005", "Sheet protector, letter, clear, heavyweight, box of 100", "binders", "box", {"carton": 10}, "box", "15.90"),
    p("BND-4006", "Index dividers, 5-tab, clear tabs", "binders", "set", {"pack": 24}, "set", "1.35"),
    p("BND-4007", "Index dividers, 8-tab, clear tabs", "binders", "set", {"pack": 24}, "set", "1.85"),
    p("BND-4008", "Exhibit tab dividers, letter, 1-25 set", "binders", "set", {"pack": 10}, "set", "6.90"),
    p("BND-4090", "View binder, 1 in, slant ring, white", "binders", "binder", {"case": 12}, "binder", "3.95",
      status="discontinued", replaced_by="BND-4001"),
    # Envelopes and labels
    p("ENV-5001", "Envelope, #10 business, white, gummed, box of 500", "mailing", "box", {"carton": 10}, "box", "21.50"),
    p("ENV-5002", "Envelope, 9x12 catalog, kraft, clasp, box of 100", "mailing", "box", {"carton": 5}, "box", "19.80"),
    p("ENV-5003", "Envelope, 10x13 catalog, kraft, box of 100", "mailing", "box", {"carton": 5}, "box", "22.40"),
    p("ENV-5004", "Address labels, 1x2-5/8 in, white, 30 per sheet, 100 sheets", "mailing", "pack", {"carton": 10}, "pack", "17.60"),
    p("ENV-5005", "Shipping labels, 2x4 in, white, 10 per sheet, 100 sheets", "mailing", "pack", {"carton": 10}, "pack", "19.40"),
    p("ENV-5006", "File folder labels, 1/3-cut, assorted colors", "mailing", "pack", {"carton": 12}, "pack", "8.30"),
    # Toner
    p("TON-6001", "Harbor laser toner HT-26, black, standard yield", "toner", "cartridge", {}, "cartridge", "84.00"),
    p("TON-6002", "Harbor laser toner HT-58, black, high yield", "toner", "cartridge", {}, "cartridge", "112.00"),
    p("TON-6003", "Harbor laser toner HT-76, black, standard yield", "toner", "cartridge", {}, "cartridge", "68.00"),
    p("TON-6004", "Harbor laser toner HT-76, cyan, standard yield", "toner", "cartridge", {}, "cartridge", "92.00"),
    p("TON-6005", "Harbor inkjet cartridge HI-64, tri-color", "toner", "cartridge", {}, "cartridge", "36.00"),
    p("TON-6090", "Harbor laser toner HT-25, black, standard yield", "toner", "cartridge", {}, "cartridge", "79.00",
      status="discontinued", replaced_by="TON-6001"),
    # Breakroom and janitorial
    p("BRK-7001", "Coffee pods, medium roast, single-serve", "breakroom", "pod", {"box": 24, "case": 96}, "box", "16.80"),
    p("BRK-7002", "Hot cup, 12 oz, paper, white", "breakroom", "cup", {"sleeve": 50, "case": 1000}, "sleeve", "4.40"),
    p("BRK-7003", "Paper towel, multifold, white", "breakroom", "pack", {"case": 16}, "case", "38.00"),
    p("BRK-7004", "Napkins, 1-ply, white, pack of 250", "breakroom", "pack", {"case": 12}, "case", "29.50"),
    p("BRK-7005", "Bottled water, 16.9 oz", "breakroom", "bottle", {"case": 24}, "case", "6.90"),
    p("BRK-7006", "Trash bags, 33 gal, black, box of 100", "breakroom", "box", {}, "box", "24.80"),
    p("BRK-7007", "Disinfecting wipes, canister of 75", "breakroom", "canister", {"case": 6}, "case", "33.00"),
    p("BRK-7008", "Hand soap refill, foaming, 1000 mL", "breakroom", "refill", {"case": 4}, "case", "41.00"),
    p("GLV-7101", "Nitrile exam gloves, powder-free, small, box of 100", "breakroom", "box", {"case": 10}, "box", "9.80"),
    p("GLV-7102", "Nitrile exam gloves, powder-free, medium, box of 100", "breakroom", "box", {"case": 10}, "box", "9.80",
      aliases=["nitrile gloves medium"]),
    p("GLV-7103", "Nitrile exam gloves, powder-free, large, box of 100", "breakroom", "box", {"case": 10}, "box", "9.80"),
    # Desk supplies
    p("DSK-8001", "Stapler, full strip, desktop, black", "desk", "stapler", {}, "stapler", "14.90"),
    p("DSK-8002", "Staples, standard 1/4 in, box of 5000", "desk", "box", {"pack": 5}, "box", "3.40"),
    p("DSK-8003", "Tape dispenser, desktop, weighted", "desk", "dispenser", {}, "dispenser", "8.90"),
    p("DSK-8004", "Invisible tape, 3/4 x 1000 in", "desk", "roll", {"pack": 12}, "pack", "22.20"),
    p("DSK-8005", "Scissors, 8 in, straight handle", "desk", "pair", {}, "pair", "5.60"),
    p("DSK-8006", "Ruler, 12 in, plastic, clear", "desk", "ruler", {"classpack": 24}, "ruler", "0.95"),
    p("DSK-8007", "Rubber bands, #33, 1 lb bag", "desk", "bag", {}, "bag", "6.20"),
    p("DSK-8008", "Calculator, desktop, 12-digit", "desk", "calculator", {}, "calculator", "13.50"),
    p("DSK-8009", "Batteries, AA alkaline, pack of 24", "desk", "pack", {}, "pack", "17.90"),
    p("DSK-8010", "Batteries, AAA alkaline, pack of 24", "desk", "pack", {}, "pack", "17.90"),
    p("DSK-8011", "Appointment cards, blank, box of 500", "desk", "box", {}, "box", "21.00"),
    # School supplies
    p("SCH-9001", "Construction paper, 9x12 in, assorted colors, 50 sheets", "school", "pack", {"case": 20}, "pack", "3.20"),
    p("SCH-9002", "Construction paper, 12x18 in, assorted colors, 50 sheets", "school", "pack", {"case": 10}, "pack", "5.90"),
    p("SCH-9003", "Glue stick, 0.21 oz, washable", "school", "stick", {"pack": 12, "classpack": 30}, "stick", "0.4250",
      fine_price=True),
    p("SCH-9004", "Crayons, 24-color box", "school", "box", {"classpack": 24}, "box", "1.45"),
    p("SCH-9005", "Chart paper pad, 24x32 in, ruled, 25 sheets", "school", "pad", {"carton": 4}, "pad", "21.50"),
    p("SCH-9006", "Pocket folder, letter, two-pocket, assorted colors", "school", "folder", {"box": 25}, "box", "8.75"),
    p("SCH-9007", "Index cards, 3x5 in, ruled, white, pack of 100", "school", "pack", {"case": 50}, "pack", "1.10"),
    p("SCH-9008", "Composition notebook, wide ruled, 100 sheets", "school", "notebook", {"case": 24}, "notebook", "1.85"),
    p("SCH-9090", "Construction paper, 9x12 in, assorted, 48 sheets, budget grade", "school", "pack", {"case": 20}, "pack", "2.80",
      status="discontinued", replaced_by="SCH-9001"),
    # Art supplies (school district's held-out alias family)
    p("ART-9101", "Tempera paint, washable, 16 oz, assorted 6-color set", "art", "set", {"case": 4}, "set", "24.00"),
    p("ART-9102", "Watercolor set, 8 colors with brush", "art", "set", {"classpack": 36}, "set", "2.40"),
    p("ART-9103", "Paint brush set, round, assorted sizes, 24 brushes", "art", "set", {}, "set", "12.60"),
    p("ART-9104", "Drawing paper, 9x12 in, 60 lb, 500 sheets", "art", "ream", {"carton": 4}, "ream", "22.80"),
    p("ART-9105", "Modeling clay, 1 lb, assorted 4-color set", "art", "set", {"classpack": 12}, "set", "7.20"),
    # Medical-office paper goods sold to the dental group
    p("MED-9201", "Exam table paper, smooth, 21 in x 225 ft", "medical", "roll", {"case": 12}, "case", "58.00",
      aliases=["exam table paper"]),
    p("MED-9202", "Patient bib, 2-ply tissue + poly, blue, 13x18 in", "medical", "bib", {"case": 500}, "case", "36.00"),
    p("MED-9203", "Sign-in sheet pad, HIPAA-style peel-off labels, 50 sheets", "medical", "pad", {"pack": 3}, "pack", "39.00"),
]

# More copy and laser paper families so lookup has overlapping descriptions and the catalog passes 100 active.
for i, (size, dims, lb, price) in enumerate([
    ("letter", "8.5x11", 28, "96.00"), ("letter", "8.5x11", 32, "118.00"), ("legal", "8.5x14", 24, "88.00"),
]):
    CATALOG.append(p(f"PAP-10{10 + i}", f"Laser paper, {size} {dims}, {lb} lb, 98 bright, white", "paper", "ream",
                     {"carton": 10 if lb < 32 else 8}, "carton", price))
for i, color in enumerate(["green", "orchid", "salmon"]):
    CATALOG.append(p(f"PAP-10{13 + i}", f"Copy paper, letter 8.5x11, 20 lb, pastel {color}", "paper", "ream",
                     {"carton": 10}, "carton", "79.00"))


def _money(value: Decimal, places: str) -> str:
    return str(value.quantize(Decimal(places), rounding=ROUND_HALF_UP))


def build_prices(catalog):
    rows = []
    for customer, discount in DISCOUNTS.items():
        for prod in catalog:
            if prod["status"] != "active":
                continue
            key = (customer, prod["sku"])
            if key in OVERRIDES:
                price, basis = OVERRIDES[key], "contract"
            else:
                raw = Decimal(prod["list_price"]) * (1 - discount)
                price = _money(raw, "0.0001" if prod.get("fine_price") else "0.01")
                basis = "list_discount"
            rows.append({"customer_id": customer, "sku": prod["sku"], "price_unit": prod["price_unit"],
                         "unit_price": price, "basis": basis})
    return {"price_list_version": f"{VERSION}.1", "currency": "USD", "prices": rows}


def build_inventory(catalog):
    rng = random.Random(INVENTORY_SEED)
    levels = []
    for prod in catalog:
        if prod["status"] != "active":
            continue
        price_unit_size = next(x["base_units"] for x in prod["packaging"] if x["unit"] == prod["price_unit"])
        on_hand = LOW_STOCK.get(prod["sku"], rng.randint(20, 400) * price_unit_size)
        levels.append({"sku": prod["sku"], "on_hand": on_hand})
    return {"snapshot_id": f"INV-{VERSION}-{INVENTORY_AS_OF}", "as_of": INVENTORY_AS_OF, "warehouse_id": "WH-01",
            "levels": levels}


def render():
    catalog = sorted(CATALOG, key=lambda r: r["sku"])
    docs = {
        "catalog.yaml": {"catalog_version": f"{VERSION}.1", "products": catalog},
        "prices.yaml": build_prices(catalog),
        "inventory.yaml": build_inventory(catalog),
    }
    header = "# GENERATED by scripts/gen_reference.py; do not edit by hand. Synthetic data.\n"
    return {name: header + yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=120)
            for name, doc in docs.items()}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--check", action="store_true", help="fail if committed files differ from regenerated output")
    args = ap.parse_args()
    out_dir = ROOT / "reference" / VERSION
    stale = []
    for name, text in render().items():
        path = out_dir / name
        if args.check:
            if not path.exists() or path.read_text() != text:
                stale.append(name)
        else:
            path.write_text(text)
    if stale:
        print(f"stale generated reference files: {', '.join(stale)}; run scripts/gen_reference.py", file=sys.stderr)
        return 1
    if args.check:
        load_reference(VERSION)  # raises on integrity problems or a stale MANIFEST.json
        return 0
    ref = load_reference(VERSION, check_manifest=False)
    manifest = {"reference_version": VERSION, "synthetic": True, "versions": ref.versions, "files": ref.file_hashes}
    (out_dir / "MANIFEST.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
