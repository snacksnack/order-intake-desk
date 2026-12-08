"""Versioned reference data for Harbor Office Supply: typed models, loader and integrity rules.

The files under reference/<version>/ are the authoritative catalog, customer directory, price lists, packaging
and inventory snapshot for the synthetic demo. load_reference() validates every record and refuses a set whose
cross-references do not hold, so later stories never meet an unpriced product or a dangling alias.
"""

import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from harbor.hashing import sha256_file
from harbor.money import UNIT_PRICE_PLACES, parse_decimal

REFERENCE_ROOT = Path(__file__).resolve().parent.parent / "reference"
FILES = ("profile.yaml", "customers.yaml", "customer_items.yaml", "catalog.yaml", "prices.yaml", "inventory.yaml")


def _price(value: object) -> Decimal:
    return parse_decimal(value, max_places=UNIT_PRICE_PLACES, field="price")  # type: ignore[arg-type]


Price = Annotated[Decimal, BeforeValidator(_price)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def normalize_text(text: str) -> str:
    return " ".join(text.casefold().split())


class Packaging(_Model):
    unit: str
    base_units: int = Field(gt=0)
    allow_fractional: bool = False


class Product(_Model):
    sku: str
    description: str
    category: str
    base_unit: str
    packaging: list[Packaging]
    price_unit: str
    list_price: Price
    status: Literal["active", "discontinued"]
    aliases: list[str] = []
    replaced_by: str | None = None
    fine_price: bool = False

    def pack(self, unit: str) -> Packaging | None:
        wanted = normalize_text(unit)
        return next((p for p in self.packaging if normalize_text(p.unit) == wanted), None)

    @property
    def price_unit_size(self) -> int:
        pack = self.pack(self.price_unit)
        assert pack is not None, f"{self.sku} price unit missing from packaging"
        return pack.base_units


class Address(_Model):
    id: str
    label: str
    lines: list[str]
    city: str
    state: str
    postal_code: str
    ship_to_ref: str | None = None


class Customer(_Model):
    id: str
    account_number: str
    name: str
    segment: str
    input_format: Literal["pdf", "xlsx", "eml"]
    aliases: list[str]
    sender_domains: list[str]
    addresses: list[Address]


class CustomerItem(_Model):
    customer_id: str
    ref: str
    sku: str
    unit: str
    family: str


class CustomerAlias(_Model):
    customer_id: str
    alias: str
    sku: str
    family: str


class PriceEntry(_Model):
    customer_id: str
    sku: str
    price_unit: str
    unit_price: Price
    basis: Literal["list_discount", "contract"]


class StockLevel(_Model):
    sku: str
    on_hand: int = Field(ge=0)


class Inventory(_Model):
    snapshot_id: str
    as_of: datetime
    warehouse_id: str
    levels: list[StockLevel]


class MoneyRules(_Model):
    arithmetic: Literal["decimal"]
    unit_price_max_places: Literal[4]
    amount_places: Literal[2]
    line_rounding: Literal["half_up"]
    subtotal: Literal["sum_of_rounded_lines"]
    total_tolerance: Price


class QuantityRules(_Model):
    max_base_units_per_line: int = Field(gt=0)
    fractional_packs: Literal["catalog_flag"]


class Profile(BaseModel):
    """The supported release profile. Sections later stories consume stay plain mappings."""

    model_config = ConfigDict(extra="allow", frozen=True)
    profile_version: str
    currency: Literal["USD"]
    money: MoneyRules
    quantity: QuantityRules


class ReferenceError(ValueError):
    def __init__(self, problems: list[str]):
        super().__init__("reference data failed integrity checks:\n  " + "\n  ".join(problems))
        self.problems = problems


class ReferenceSet(_Model):
    version: str
    profile: Profile
    customers: list[Customer]
    products: list[Product]
    customer_items: list[CustomerItem]
    customer_aliases: list[CustomerAlias]
    prices: list[PriceEntry]
    inventory: Inventory
    versions: dict[str, str]
    file_hashes: dict[str, str]

    def product(self, sku: str) -> Product:
        return next(p for p in self.products if p.sku == sku)

    def customer(self, customer_id: str) -> Customer:
        return next(c for c in self.customers if c.id == customer_id)

    def price(self, customer_id: str, sku: str) -> PriceEntry:
        return next(p for p in self.prices if p.customer_id == customer_id and p.sku == sku)

    def customer_item(self, customer_id: str, ref: str) -> CustomerItem:
        return next(i for i in self.customer_items if i.customer_id == customer_id and i.ref == ref)

    def on_hand(self, sku: str) -> int:
        return next(s.on_hand for s in self.inventory.levels if s.sku == sku)

    @property
    def active_products(self) -> list[Product]:
        return [p for p in self.products if p.status == "active"]


def _read(path: Path) -> dict:
    return yaml.safe_load(path.read_text())


def load_reference(version: str = "v1", root: Path = REFERENCE_ROOT, *, check_manifest: bool = True) -> ReferenceSet:
    folder = root / version
    raw = {name: _read(folder / name) for name in FILES}
    ref = ReferenceSet(
        version=version,
        profile=Profile(**raw["profile.yaml"]),
        customers=raw["customers.yaml"]["customers"],
        products=raw["catalog.yaml"]["products"],
        customer_items=raw["customer_items.yaml"]["customer_items"],
        customer_aliases=raw["customer_items.yaml"]["customer_aliases"],
        prices=raw["prices.yaml"]["prices"],
        inventory=raw["inventory.yaml"],
        versions={
            "profile": raw["profile.yaml"]["profile_version"],
            "directory": raw["customers.yaml"]["directory_version"],
            "mapping": raw["customer_items.yaml"]["mapping_version"],
            "catalog": raw["catalog.yaml"]["catalog_version"],
            "price_list": raw["prices.yaml"]["price_list_version"],
            "inventory": raw["inventory.yaml"]["snapshot_id"],
        },
        file_hashes={name: sha256_file(folder / name) for name in FILES},
    )
    problems = integrity_problems(ref)
    if check_manifest:
        problems += manifest_problems(ref, folder)
    if problems:
        raise ReferenceError(problems)
    return ref


def manifest_problems(ref: ReferenceSet, folder: Path) -> list[str]:
    path = folder / "MANIFEST.json"
    if not path.exists():
        return [f"{path.name} missing; run scripts/gen_reference.py"]
    manifest = json.loads(path.read_text())
    problems = []
    if manifest.get("files") != ref.file_hashes:
        problems.append("MANIFEST.json hashes do not match the reference files; run scripts/gen_reference.py")
    if manifest.get("versions") != ref.versions:
        problems.append("MANIFEST.json versions do not match the reference files")
    return problems


def _dupes(values: list[str]) -> set[str]:
    seen: set[str] = set()
    return {v for v in values if v in seen or seen.add(v)}  # type: ignore[func-returns-value]


def integrity_problems(ref: ReferenceSet) -> list[str]:
    problems: list[str] = []
    skus = {p.sku: p for p in ref.products}
    customers = {c.id: c for c in ref.customers}

    for label, values in [
        ("SKU", [p.sku for p in ref.products]),
        ("customer id", [c.id for c in ref.customers]),
        ("address id", [a.id for c in ref.customers for a in c.addresses]),
        ("customer item ref", [f"{i.customer_id}:{i.ref}" for i in ref.customer_items]),
        ("price row", [f"{p.customer_id}:{p.sku}" for p in ref.prices]),
        ("stock row", [s.sku for s in ref.inventory.levels]),
    ]:
        for dupe in sorted(_dupes(values)):
            problems.append(f"duplicate {label}: {dupe}")

    if len(ref.active_products) < 100:
        problems.append(f"only {len(ref.active_products)} active products; the profile requires at least 100")
    if not any(p.status == "discontinued" for p in ref.products):
        problems.append("no discontinued products")

    for prod in ref.products:
        units = [normalize_text(p.unit) for p in prod.packaging]
        if _dupes(units):
            problems.append(f"{prod.sku}: duplicate packaging units")
        base = prod.pack(prod.base_unit)
        if base is None or base.base_units != 1:
            problems.append(f"{prod.sku}: base unit {prod.base_unit!r} must be packaging with base_units 1")
        if prod.pack(prod.price_unit) is None:
            problems.append(f"{prod.sku}: price unit {prod.price_unit!r} is not a packaging unit")
        if prod.status == "discontinued":
            if not prod.replaced_by or prod.replaced_by not in skus or skus[prod.replaced_by].status != "active":
                problems.append(f"{prod.sku}: discontinued without an active replaced_by")
        elif prod.replaced_by:
            problems.append(f"{prod.sku}: active product has replaced_by")

    priced = {(p.customer_id, p.sku): p for p in ref.prices}
    for price in ref.prices:
        prod = skus.get(price.sku)
        if prod is None or price.customer_id not in customers:
            problems.append(f"price for unknown customer or SKU: {price.customer_id} {price.sku}")
            continue
        if prod.status != "active":
            problems.append(f"price for discontinued {price.sku}")
        if price.price_unit != prod.price_unit:
            problems.append(f"{price.sku}: price unit {price.price_unit} differs from catalog {prod.price_unit}")
        if price.unit_price <= 0:
            problems.append(f"{price.customer_id} {price.sku}: non-positive price")
    for cust in ref.customers:
        for prod in ref.active_products:
            if (cust.id, prod.sku) not in priced:
                problems.append(f"{cust.id}: no price for active {prod.sku}")

    stocked = {s.sku for s in ref.inventory.levels}
    for prod in ref.active_products:
        if prod.sku not in stocked:
            problems.append(f"{prod.sku}: no inventory level")
    for sku in stocked - set(skus):
        problems.append(f"inventory for unknown SKU {sku}")

    for item in ref.customer_items:
        prod = skus.get(item.sku)
        if item.customer_id not in customers or prod is None:
            problems.append(f"customer item {item.ref}: unknown customer or SKU")
        elif prod.pack(item.unit) is None:
            problems.append(f"customer item {item.ref}: unit {item.unit!r} not in {item.sku} packaging")

    alias_scope: dict[tuple[str, str], str] = {}
    scoped = [("catalog", a, p.sku) for p in ref.products for a in p.aliases]
    scoped += [(a.customer_id, a.alias, a.sku) for a in ref.customer_aliases]
    for scope, alias, sku in scoped:
        if sku not in skus:
            problems.append(f"alias {alias!r} points to unknown SKU {sku}")
        key = (scope, normalize_text(alias))
        if key in alias_scope and alias_scope[key] != sku:
            problems.append(f"alias {alias!r} maps to two SKUs in scope {scope}")
        alias_scope[key] = sku

    for cust in ref.customers:
        refs = [a.ship_to_ref for a in cust.addresses if a.ship_to_ref]
        if _dupes(refs):
            problems.append(f"{cust.id}: duplicate ship_to_ref")
    return problems
