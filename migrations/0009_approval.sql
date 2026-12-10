-- RC1-747: approval of the exact revision, the immutable submission intent and its job (ADR 0019); one controlled
-- path for case state, with its audit event written in the same statement.

-- --- case state: allowed edges, events, and the trigger that enforces both --------------------------------------

CREATE TABLE case_transitions (
    from_status  text NOT NULL,
    to_status    text NOT NULL,
    PRIMARY KEY (from_status, to_status)
);
INSERT INTO case_transitions (from_status, to_status) VALUES
    ('received', 'extracting'),
    ('extracting', 'draft_ready'), ('extracting', 'technical_hold'), ('extracting', 'needs_manual'),
    ('technical_hold', 'received'),
    ('draft_ready', 'linked_repeat'), ('draft_ready', 'approved');
CREATE TRIGGER case_transitions_immutable BEFORE UPDATE OR DELETE ON case_transitions
    FOR EACH ROW EXECUTE FUNCTION refuse_change();

CREATE TABLE case_events (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    case_id      uuid NOT NULL REFERENCES cases (id),
    from_status  text NOT NULL,
    to_status    text NOT NULL,
    actor        text NOT NULL,
    reason       text,
    ref          jsonb NOT NULL DEFAULT '{}',
    created_at   timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX case_events_by_case ON case_events (case_id, id);
CREATE TRIGGER case_events_immutable BEFORE UPDATE OR DELETE ON case_events
    FOR EACH ROW EXECUTE FUNCTION refuse_change();

-- harbor.states.transition sets `harbor.transition` (transaction-local) to a JSON object naming the case, the edge,
-- the actor and the reason, then updates the row. Without a matching context the change is refused, so a direct
-- update along an allowed edge is refused too. The event is written here, and the context is cleared after one use.
CREATE FUNCTION cases_transition() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    raw text := current_setting('harbor.transition', true);
    ctx jsonb;
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.status <> 'received' THEN
            RAISE EXCEPTION 'a case starts as received, not %', NEW.status USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END IF;
    IF NEW.status IS NOT DISTINCT FROM OLD.status THEN
        RETURN NEW;
    END IF;
    IF raw IS NULL OR raw = '' THEN
        RAISE EXCEPTION 'case % status % -> %: status changes go through harbor.states.transition',
            OLD.id, OLD.status, NEW.status USING ERRCODE = 'insufficient_privilege';
    END IF;
    ctx := raw::jsonb;
    IF ctx ->> 'case_id' IS DISTINCT FROM OLD.id::text OR ctx ->> 'from' IS DISTINCT FROM OLD.status
            OR ctx ->> 'to' IS DISTINCT FROM NEW.status THEN
        RAISE EXCEPTION 'case % status % -> %: does not match the transition context', OLD.id, OLD.status, NEW.status
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM case_transitions WHERE from_status = OLD.status AND to_status = NEW.status) THEN
        RAISE EXCEPTION 'case % status % -> % is not an allowed transition', OLD.id, OLD.status, NEW.status
            USING ERRCODE = 'check_violation';
    END IF;
    INSERT INTO case_events (case_id, from_status, to_status, actor, reason, ref)
    VALUES (OLD.id, OLD.status, NEW.status, ctx ->> 'actor', ctx ->> 'reason', COALESCE(ctx -> 'ref', '{}'));
    PERFORM set_config('harbor.transition', '', true);
    RETURN NEW;
END $$;
CREATE TRIGGER cases_transition BEFORE INSERT OR UPDATE OF status ON cases
    FOR EACH ROW EXECUTE FUNCTION cases_transition();

-- --- approvals ---------------------------------------------------------------------------------------------------

-- One row per approval. Append-only. Only a person can approve: an Okta subject or the local developer.
CREATE TABLE approvals (
    id                  uuid PRIMARY KEY,
    case_id             uuid NOT NULL REFERENCES cases (id),
    scope               text NOT NULL,
    revision_id         bigint NOT NULL,
    revision_number     integer NOT NULL,
    revision_sha256     char(64) NOT NULL,
    report_id           bigint NOT NULL,
    report_sha256       char(64) NOT NULL,
    ruleset_version     text NOT NULL,
    reference_versions  jsonb NOT NULL,   -- reference version and files, ERP dataset, price and catalog versions
    facts_observed_at   timestamptz NOT NULL,
    facts_age_seconds   numeric NOT NULL,
    business_sha256     char(64) NOT NULL CHECK (business_sha256 ~ '^[0-9a-f]{64}$'),
    command_sha256      char(64) NOT NULL CHECK (command_sha256 ~ '^[0-9a-f]{64}$'),
    approved_by         text NOT NULL CHECK (approved_by ~ '^okta:.+$' OR approved_by = 'dev:local'),
    approved_at         timestamptz NOT NULL,
    client_request_id   text NOT NULL,
    request_id          text,
    FOREIGN KEY (case_id, revision_id) REFERENCES revisions (case_id, id),
    FOREIGN KEY (report_id, revision_id) REFERENCES validation_reports (id, revision_id),
    UNIQUE (revision_id),
    UNIQUE (id, case_id)
);
CREATE TRIGGER approvals_immutable BEFORE UPDATE OR DELETE ON approvals
    FOR EACH ROW EXECUTE FUNCTION refuse_change();

-- --- submission intents ------------------------------------------------------------------------------------------

CREATE TABLE submission_intents (
    id                    uuid PRIMARY KEY,
    approval_id           uuid NOT NULL UNIQUE,
    case_id               uuid NOT NULL,
    scope                 text NOT NULL,
    customer_id           text NOT NULL,
    po_normalized         text NOT NULL,
    dataset               text NOT NULL,
    external_ref          text NOT NULL CHECK (length(external_ref) BETWEEN 8 AND 100),
    external_ref_version  text NOT NULL,
    idempotency_key       text NOT NULL UNIQUE,
    command               jsonb NOT NULL,
    business_sha256       char(64) NOT NULL,
    command_sha256        char(64) NOT NULL,
    status                text NOT NULL DEFAULT 'pending' CHECK (status IN
                              ('pending', 'dispatching', 'outcome_unknown', 'confirmed', 'rejected_no_create')),
    no_create_proof       jsonb,
    created_at            timestamptz NOT NULL DEFAULT now(),
    updated_at            timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (approval_id, case_id) REFERENCES approvals (id, case_id),
    -- Only a verified no-create rejection may close an intent without an order, and only it releases the PO.
    CHECK ((status = 'rejected_no_create') = (no_create_proof IS NOT NULL)),
    CHECK (status <> 'rejected_no_create' OR (no_create_proof ->> 'classification' = 'REJECTED'
           AND no_create_proof ->> 'no_order_created' = 'true' AND no_create_proof ->> 'no_stock_reserved' = 'true'))
);
CREATE UNIQUE INDEX submission_intents_one_open_per_po ON submission_intents (scope, customer_id, po_normalized)
    WHERE status <> 'rejected_no_create';
CREATE UNIQUE INDEX submission_intents_one_open_per_ref ON submission_intents (dataset, external_ref)
    WHERE status <> 'rejected_no_create';
CREATE UNIQUE INDEX submission_intents_one_open_per_case ON submission_intents (case_id)
    WHERE status <> 'rejected_no_create';
CREATE INDEX submission_intents_by_identity ON submission_intents (scope, customer_id, po_normalized, created_at);

-- The command, its hashes, the reference and the key never change; status moves only along these edges, and
-- nothing leaves confirmed or rejected_no_create.
CREATE FUNCTION submission_intents_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'submission_intents rows are never deleted' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF (NEW.id, NEW.approval_id, NEW.case_id, NEW.scope, NEW.customer_id, NEW.po_normalized, NEW.dataset,
        NEW.external_ref, NEW.external_ref_version, NEW.idempotency_key, NEW.command, NEW.business_sha256,
        NEW.command_sha256, NEW.created_at)
       IS DISTINCT FROM
       (OLD.id, OLD.approval_id, OLD.case_id, OLD.scope, OLD.customer_id, OLD.po_normalized, OLD.dataset,
        OLD.external_ref, OLD.external_ref_version, OLD.idempotency_key, OLD.command, OLD.business_sha256,
        OLD.command_sha256, OLD.created_at) THEN
        RAISE EXCEPTION 'a submission intent''s command and identity are immutable'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF OLD.no_create_proof IS NOT NULL AND NEW.no_create_proof IS DISTINCT FROM OLD.no_create_proof THEN
        RAISE EXCEPTION 'a no-create proof is never changed' USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NEW.status IS DISTINCT FROM OLD.status AND (OLD.status, NEW.status) NOT IN (
            ('pending', 'dispatching'),
            ('dispatching', 'outcome_unknown'), ('dispatching', 'confirmed'), ('dispatching', 'rejected_no_create'),
            ('outcome_unknown', 'dispatching'), ('outcome_unknown', 'confirmed'),
            ('outcome_unknown', 'rejected_no_create')) THEN
        RAISE EXCEPTION 'submission intent % -> % is not allowed', OLD.status, NEW.status
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER submission_intents_guard BEFORE UPDATE OR DELETE ON submission_intents
    FOR EACH ROW EXECUTE FUNCTION submission_intents_guard();

-- --- approval requests: exact replays and confirmations ----------------------------------------------------------

CREATE TABLE approval_requests (
    actor              text NOT NULL,
    client_request_id  text NOT NULL CHECK (length(client_request_id) BETWEEN 8 AND 200),
    fingerprint        char(64) NOT NULL,
    scope              text NOT NULL,
    case_id            uuid NOT NULL REFERENCES cases (id),
    outcome            text NOT NULL CHECK (outcome IN ('approved', 'confirmed_existing')),
    approval_id        uuid NOT NULL,
    intent_id          uuid NOT NULL REFERENCES submission_intents (id),
    request_id         text,
    created_at         timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (actor, client_request_id),
    FOREIGN KEY (approval_id, case_id) REFERENCES approvals (id, case_id)
);
CREATE TRIGGER approval_requests_immutable BEFORE UPDATE OR DELETE ON approval_requests
    FOR EACH ROW EXECUTE FUNCTION refuse_change();

-- --- the submit job, on the shared queue (ADR 0004) -------------------------------------------------------------

ALTER TABLE jobs ADD COLUMN intent_id uuid REFERENCES submission_intents (id);
ALTER TABLE jobs DROP CONSTRAINT jobs_kind_check;
ALTER TABLE jobs ADD CONSTRAINT jobs_kind_check CHECK (kind IN ('extract', 'validate', 'submit'));
ALTER TABLE jobs ADD CONSTRAINT jobs_intent_matches_kind CHECK ((kind = 'submit') = (intent_id IS NOT NULL));
CREATE UNIQUE INDEX jobs_one_submit_per_intent ON jobs (intent_id) WHERE kind = 'submit';
