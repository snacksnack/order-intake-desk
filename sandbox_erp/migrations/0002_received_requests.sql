-- Contract v1.2 (RC1-748). Receipt lines carry the price unit the order was accepted in, and the simulator logs the
-- SHA-256 of every create request's raw body, so tests can prove the bytes the destination received are the bytes
-- the order desk stored. The log is simulator-only ground truth: the order API never returns it, and the order
-- desk's reconciliation (RC1-749) must rely on the public contract, not on this table.

ALTER TABLE order_lines ADD COLUMN price_unit text;

CREATE TABLE received_requests (
    id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    idempotency_key  text,
    dataset          text NOT NULL,
    external_ref     text NOT NULL,
    body_sha256      char(64) NOT NULL,
    received_at      timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX received_requests_by_key ON received_requests (idempotency_key, id);
CREATE TRIGGER received_requests_immutable BEFORE UPDATE OR DELETE ON received_requests
    FOR EACH ROW EXECUTE FUNCTION refuse_change();
