"""The order contract (PRD section 12, docs/sandbox-erp-contract.md).

Decimals travel as canonical strings, so the same business content always serializes to the same bytes and the
same SHA-256 (SU-02): amounts with exactly two places, unit prices with two to four places and no trailing zero
past the cent, quantities without trailing zeros.
"""

import hashlib
import json
from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

CONTRACT_VERSION = "1.0"
PAYLOAD_SCHEMA_VERSION = "order-1.0"

AMOUNT = r"^(0|[1-9]\d*)\.\d{2}$"
UNIT_PRICE = r"^(0|[1-9]\d*)\.\d{2}(\d?[1-9])?$"
QUANTITY = r"^(0|[1-9]\d*)(\.\d*[1-9])?$"

CAPABILITIES = {
    "contract_version": CONTRACT_VERSION,
    "payload_schema_version": PAYLOAD_SCHEMA_VERSION,
    "durable_idempotency": True,          # a key's result is stored with the order, in the same transaction
    "authoritative_lookup": True,         # by external reference and by idempotency key
    "atomic_acceptance": True,            # terms, stock, reservation, order and receipt commit together
    "structured_no_create_rejection": True,
    "lookup_consistency": "read_your_writes",   # unless the delay-lookup fault is armed
    "compared_fields": ["customer_id", "ship_to.address_id", "currency", "lines[].sku", "lines[].unit",
                        "lines[].quantity", "lines[].base_quantity", "lines[].price_unit", "lines[].unit_price",
                        "lines[].amount", "subtotal"],
}

# Business rejections: the order was checked against current facts and refused. Every one guarantees that no
# order and no stock reservation was created.
REJECTION_CODES = {
    "UNKNOWN_CUSTOMER", "UNKNOWN_SHIP_TO", "UNKNOWN_SKU", "DISCONTINUED_SKU", "UNIT_NOT_SOLD", "FRACTIONAL_PACK",
    "BASE_QUANTITY_MISMATCH", "PRICE_UNIT_MISMATCH", "PRICE_CHANGED", "AMOUNT_MISMATCH", "SUBTOTAL_MISMATCH",
    "INSUFFICIENT_STOCK", "CURRENCY_UNSUPPORTED", "INJECTED_REJECTION",
}


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PoReference(_Strict):
    original: str = Field(min_length=1, max_length=100)
    normalized: str = Field(min_length=1, max_length=100)


class ShipTo(_Strict):
    address_id: str
    lines: list[str] = Field(min_length=1)
    city: str
    state: str
    postal_code: str


class OrderLine(_Strict):
    line_ref: str = Field(min_length=1, max_length=50)   # the submitter's line identity, returned in the receipt
    sku: str
    unit: str
    quantity: str = Field(pattern=QUANTITY)
    base_quantity: int = Field(gt=0)
    price_unit: str
    unit_price: str = Field(pattern=UNIT_PRICE)
    amount: str = Field(pattern=AMOUNT)


class Traceability(_Strict):
    case_id: str
    revision: int = Field(ge=1)
    approval_id: str


class OrderPayload(_Strict):
    schema_version: Literal["order-1.0"]
    dataset: str                     # distributor/dataset namespace
    external_ref: str = Field(min_length=8, max_length=100)
    customer_id: str
    po_reference: PoReference
    ship_to: ShipTo
    requested_date: date | None     # required key, may be null: every payload hashes the same field set
    currency: str
    lines: list[OrderLine] = Field(min_length=1, max_length=100)
    subtotal: str = Field(pattern=AMOUNT)
    traceability: Traceability

    @model_validator(mode="after")
    def _unique_line_refs(self):
        refs = [line.line_ref for line in self.lines]
        if len(set(refs)) != len(refs):
            raise ValueError("line_ref values must be unique within an order")
        return self


def canonical_bytes(payload: OrderPayload | dict) -> bytes:
    data = payload.model_dump(mode="json") if isinstance(payload, OrderPayload) else payload
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def payload_sha256(payload: OrderPayload | dict) -> str:
    return hashlib.sha256(canonical_bytes(payload)).hexdigest()
