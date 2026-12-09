-- Sandbox ERP (RC1-748). Every business row belongs to a dataset: a reset seeds a new dataset and retires the old
-- one, so a delayed request against a retired dataset cannot touch a fresh demo (PRD SU-09).

CREATE TABLE datasets (
    id                 text PRIMARY KEY,
    reference_version  text NOT NULL,
    catalog_version    text NOT NULL,
    price_version      text NOT NULL,
    seeded_at          timestamptz NOT NULL DEFAULT now(),
    retired_at         timestamptz
);
CREATE UNIQUE INDEX datasets_one_current ON datasets ((true)) WHERE retired_at IS NULL;

CREATE TABLE customers (
    dataset         text NOT NULL REFERENCES datasets (id),
    id              text NOT NULL,
    account_number  text NOT NULL,
    name            text NOT NULL,
    PRIMARY KEY (dataset, id)
);

CREATE TABLE addresses (
    dataset      text NOT NULL,
    id           text NOT NULL,
    customer_id  text NOT NULL,
    label        text NOT NULL,
    lines        jsonb NOT NULL,
    city         text NOT NULL,
    state        text NOT NULL,
    postal_code  text NOT NULL,
    PRIMARY KEY (dataset, id),
    FOREIGN KEY (dataset, customer_id) REFERENCES customers (dataset, id)
);

CREATE TABLE products (
    dataset          text NOT NULL REFERENCES datasets (id),
    sku              text NOT NULL,
    description      text NOT NULL,
    status           text NOT NULL CHECK (status IN ('active', 'discontinued')),
    base_unit        text NOT NULL,
    price_unit       text NOT NULL,
    price_unit_size  integer NOT NULL CHECK (price_unit_size > 0),
    packaging        jsonb NOT NULL,          -- [{unit, base_units, allow_fractional}]
    PRIMARY KEY (dataset, sku)
);

CREATE TABLE prices (
    dataset      text NOT NULL,
    customer_id  text NOT NULL,
    sku          text NOT NULL,
    price_unit   text NOT NULL,
    unit_price   numeric(12, 4) NOT NULL CHECK (unit_price > 0),
    updated_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (dataset, customer_id, sku),
    FOREIGN KEY (dataset, customer_id) REFERENCES customers (dataset, id),
    FOREIGN KEY (dataset, sku) REFERENCES products (dataset, sku)
);

CREATE TABLE stock (
    dataset     text NOT NULL,
    sku         text NOT NULL,
    on_hand     integer NOT NULL CHECK (on_hand >= 0),
    reserved    integer NOT NULL DEFAULT 0 CHECK (reserved >= 0 AND reserved <= on_hand),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (dataset, sku),
    FOREIGN KEY (dataset, sku) REFERENCES products (dataset, sku)
);

CREATE SEQUENCE order_numbers START 10001;

-- One order per external reference per dataset: the final guard against a second create (SU-03, SU-07).
CREATE TABLE orders (
    id              text PRIMARY KEY,
    dataset         text NOT NULL REFERENCES datasets (id),
    external_ref    text NOT NULL,
    customer_id     text NOT NULL,
    payload         jsonb NOT NULL,       -- the accepted business payload, as received
    payload_sha256  char(64) NOT NULL,
    subtotal        numeric(14, 2) NOT NULL,
    committed_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (dataset, external_ref),
    FOREIGN KEY (dataset, customer_id) REFERENCES customers (dataset, id)
);

CREATE TABLE order_lines (
    order_id         text NOT NULL REFERENCES orders (id),
    line_no          integer NOT NULL,
    line_ref         text NOT NULL,       -- the submitter's line identity, kept for line mapping (SU-05, AT-13)
    sku              text NOT NULL,
    unit             text NOT NULL,
    quantity         numeric(14, 4) NOT NULL,
    base_quantity    integer NOT NULL CHECK (base_quantity > 0),
    unit_price       numeric(12, 4) NOT NULL,
    amount           numeric(14, 2) NOT NULL,
    PRIMARY KEY (order_id, line_no),
    UNIQUE (order_id, line_ref)
);

CREATE TABLE reservations (
    order_id       text NOT NULL REFERENCES orders (id),
    dataset        text NOT NULL,
    sku            text NOT NULL,
    base_quantity  integer NOT NULL CHECK (base_quantity > 0),
    PRIMARY KEY (order_id, sku),
    FOREIGN KEY (dataset, sku) REFERENCES products (dataset, sku)
);

-- The idempotency receipt. Inserted first in the create transaction, so a concurrent request with the same key
-- waits on this row and then replays the stored result. Business rejections are stored too: a key's result is
-- final, and a corrected order is sent under a new key (SU-07).
CREATE TABLE idempotency_records (
    dataset          text NOT NULL REFERENCES datasets (id),
    key              text NOT NULL CHECK (length(key) BETWEEN 8 AND 200),
    request_sha256   char(64) NOT NULL,
    external_ref     text NOT NULL,
    outcome          text NOT NULL CHECK (outcome IN ('created', 'rejected')),
    order_id         text REFERENCES orders (id),
    status_code      integer NOT NULL,
    response         jsonb NOT NULL,
    created_at       timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (dataset, key),
    CHECK ((outcome = 'created') = (order_id IS NOT NULL))
);

-- Simulator-only: armed faults and the ground truth of every injected event (PRD 12.2). Never exposed through the
-- order API; read only with the admin token.
CREATE TABLE faults (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    kind        text NOT NULL,
    match_ref   text,                  -- external_ref to match; NULL matches the next request
    params      jsonb NOT NULL DEFAULT '{}',
    remaining   integer NOT NULL DEFAULT 1 CHECK (remaining >= 0),
    armed_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE fault_events (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    fault_id      bigint NOT NULL REFERENCES faults (id),
    kind          text NOT NULL,
    external_ref  text,
    ground_truth  jsonb NOT NULL,      -- what really happened, e.g. {"order_created": true, "order_id": ...}
    at            timestamptz NOT NULL DEFAULT now()
);

-- Lookup visibility delay (fault): an order becomes visible to lookup only after this time.
CREATE TABLE lookup_delays (
    order_id       text PRIMARY KEY REFERENCES orders (id),
    visible_after  timestamptz NOT NULL
);

CREATE FUNCTION refuse_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% is append-only', TG_TABLE_NAME USING ERRCODE = 'insufficient_privilege';
END $$;
CREATE TRIGGER orders_immutable BEFORE UPDATE OR DELETE ON orders FOR EACH ROW EXECUTE FUNCTION refuse_change();
CREATE TRIGGER order_lines_immutable BEFORE UPDATE OR DELETE ON order_lines
    FOR EACH ROW EXECUTE FUNCTION refuse_change();
CREATE TRIGGER idempotency_immutable BEFORE UPDATE OR DELETE ON idempotency_records
    FOR EACH ROW EXECUTE FUNCTION refuse_change();
