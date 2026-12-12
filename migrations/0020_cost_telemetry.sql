-- RC1-754: cost per intake mirrored to Datadog (ADR 0033).
--
-- 1. model_calls gains two facts it already knew at settlement: thinking tokens (reported inside output_tokens) and
--    whether billing was unknown (a timeout after sending, charged at its worst case). Both are written only when a
--    row is inserted or settled; the settle-once trigger is unchanged. Older rows keep NULL / false: their billing
--    state stays readable from the `detail` marker, and harbor.cost_kpi reads both.
-- 2. cost_emissions: the outbox. One row per case, written in the transaction that records the case's model-final
--    extraction outcome. It is the app's record of the cost per intake at that moment and of the tags it was sent
--    with, whether or not Datadog is configured.
-- 3. cost_emission_sends: each attempt to send one emission, and its result. Codes and HTTP statuses only.

ALTER TABLE model_calls ADD COLUMN thinking_tokens integer CHECK (thinking_tokens IS NULL OR thinking_tokens >= 0);
ALTER TABLE model_calls ADD COLUMN billing_unknown boolean NOT NULL DEFAULT false;

CREATE TABLE cost_emissions (
    case_id                 uuid PRIMARY KEY REFERENCES cases (id),
    cost_usd                numeric(12, 6) NOT NULL CHECK (cost_usd >= 0),
    settled_usd             numeric(12, 6) NOT NULL,
    unsettled_reserved_usd  numeric(12, 6) NOT NULL,
    billing_unknown_usd     numeric(12, 6) NOT NULL,
    calls_sent              integer NOT NULL CHECK (calls_sent >= 0),
    pages                   integer NOT NULL CHECK (pages >= 0),
    lines                   integer NOT NULL CHECK (lines >= 0),
    outcome                 text NOT NULL CHECK (outcome IN ('draft', 'over_budget', 'refused', 'needs_manual')),
    format                  text NOT NULL CHECK (format IN ('pdf', 'paste', 'xlsx', 'eml', 'other')),
    customer                text NOT NULL CHECK (customer ~ '^(CUS-[0-9]{4}|unresolved|none)$'),
    model                   text NOT NULL CHECK (model ~ '^(claude-[a-z0-9-]{1,60}|mixed|none)$'),
    attempt_count           text NOT NULL CHECK (attempt_count IN ('0', '1', '2', '3_plus')),
    size_band               text NOT NULL CHECK (size_band IN ('reference', 'scaled')),
    created_at              timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK (cost_usd = settled_usd + unsettled_reserved_usd)
);

CREATE TABLE cost_emission_sends (
    id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    case_id   uuid NOT NULL REFERENCES cost_emissions (case_id),
    result    text NOT NULL CHECK (result IN ('sent', 'failed', 'disabled')),
    detail    text CHECK (detail IS NULL OR detail ~ '^[A-Za-z0-9_.:= -]{1,120}$'),   -- an error class or status
    sent_at   timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX cost_emission_sends_case ON cost_emission_sends (case_id, id DESC);

CREATE TRIGGER cost_emissions_immutable BEFORE UPDATE OR DELETE ON cost_emissions
    FOR EACH ROW EXECUTE FUNCTION refuse_change();
CREATE TRIGGER cost_emission_sends_immutable BEFORE UPDATE OR DELETE ON cost_emission_sends
    FOR EACH ROW EXECUTE FUNCTION refuse_change();
CREATE TRIGGER cost_emissions_no_truncate BEFORE TRUNCATE ON cost_emissions
    FOR EACH STATEMENT EXECUTE FUNCTION refuse_truncate();
CREATE TRIGGER cost_emission_sends_no_truncate BEFORE TRUNCATE ON cost_emission_sends
    FOR EACH STATEMENT EXECUTE FUNCTION refuse_truncate();
