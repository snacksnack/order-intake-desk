-- RC1-777: resolve submission conflicts from evidence (ADR 0028; PRD section 16, NF-07).
--
-- 1. conflict_verify_episodes: one verification budget per PO identity at a time, append-only and linear per identity
--    (seq 1, 2, ...; each later episode names its predecessor). An episode is opened by a person, for one target
--    intent, and owns one lookup-only `conflict_verify` job. Its budget is that job's lookups and window.
-- 2. submission_conflict_resolutions: a created outcome, adjudicated from evidence: the target intent, the fresh
--    verified lookup that proves the order, the actor and the reason. There is no "not created" resolution.
--    submission_conflict_resolution_items: the conflicts it closes, each at most once.
--    submission_resolution_evidence: every created or rejected answer about the target intent, with its role: the
--    proof, a receipt that corroborates it, or an answer set aside as contradicted by it. Nothing is deleted or changed.
-- 3. conflict_requests: exact replays of verify, renew and resolve requests.
-- 4. open_submission_conflicts(): conflicts no resolution has closed.
-- 5. The case edge submission_hold -> submitted, only with a created resolution of the case's latest intent, written
--    in the same transaction.
--
-- Every reader that blocks approval, reopening, a replacement intent or a dispatch (migrations 0012-0014, harbor.
-- readiness, harbor.approval, harbor.submit_worker) still counts every conflict row, resolved or not. A created
-- resolution means an order exists for the PO, so none of those actions may proceed; ADR 0022's reopening and
-- carry-forward rules are unchanged.
--
-- Lock order, unchanged: job rows (ID order), then the intent row, then the case row, then the identity key.

-- --- the verification job -------------------------------------------------------------------------------------------

ALTER TABLE jobs DROP CONSTRAINT jobs_kind_check;
ALTER TABLE jobs ADD CONSTRAINT jobs_kind_check CHECK (kind IN ('extract', 'validate', 'submit', 'conflict_verify'));
ALTER TABLE jobs DROP CONSTRAINT jobs_intent_matches_kind;
ALTER TABLE jobs ADD CONSTRAINT jobs_intent_matches_kind
    CHECK ((kind IN ('submit', 'conflict_verify')) = (intent_id IS NOT NULL));
ALTER TABLE jobs DROP CONSTRAINT jobs_retry_is_submit;
ALTER TABLE jobs ADD CONSTRAINT jobs_retry_is_submit
    CHECK (state <> 'retry_scheduled' OR kind IN ('submit', 'conflict_verify'));
ALTER TABLE jobs DROP CONSTRAINT jobs_exhausted_is_submit;
ALTER TABLE jobs ADD CONSTRAINT jobs_exhausted_is_submit
    CHECK (state <> 'exhausted' OR kind IN ('submit', 'conflict_verify'));

-- --- verification episodes ------------------------------------------------------------------------------------------

CREATE TABLE conflict_verify_episodes (
    id                 bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    scope              text NOT NULL,
    customer_id        text NOT NULL,
    po_normalized      text NOT NULL,
    seq                integer NOT NULL CHECK (seq >= 1),
    previous_id        bigint,
    previous_seq       integer,
    intent_id          uuid NOT NULL REFERENCES submission_intents (id),
    case_id            uuid NOT NULL REFERENCES cases (id),
    opened_reason      text NOT NULL CHECK (opened_reason IN ('new', 'renewal')),
    actor              text NOT NULL CHECK (actor ~ '^okta:.+$' OR actor = 'dev:local'),
    reason             text NOT NULL CHECK (reason = btrim(reason) AND length(reason) BETWEEN 3 AND 500),
    request_id         text,
    created_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (scope, customer_id, po_normalized, seq),       -- one position per identity, taken once
    UNIQUE (scope, customer_id, po_normalized, id, seq),
    CHECK ((seq = 1) = (previous_id IS NULL)),
    CHECK ((previous_id IS NULL) = (previous_seq IS NULL)),
    CHECK (previous_seq IS NULL OR previous_seq = seq - 1),
    CHECK (opened_reason = 'new' OR seq > 1),
    FOREIGN KEY (scope, customer_id, po_normalized, previous_id, previous_seq)
        REFERENCES conflict_verify_episodes (scope, customer_id, po_normalized, id, seq)
);
CREATE INDEX conflict_verify_episodes_by_case ON conflict_verify_episodes (case_id, id);

CREATE FUNCTION conflict_verify_episodes_bind() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM submission_intents WHERE id = NEW.intent_id AND case_id = NEW.case_id
                   AND scope = NEW.scope AND customer_id = NEW.customer_id AND po_normalized = NEW.po_normalized) THEN
        RAISE EXCEPTION 'a verification episode names its intent''s own case and PO identity'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER conflict_verify_episodes_bind BEFORE INSERT ON conflict_verify_episodes
    FOR EACH ROW EXECUTE FUNCTION conflict_verify_episodes_bind();

ALTER TABLE jobs ADD COLUMN episode_id bigint REFERENCES conflict_verify_episodes (id);
ALTER TABLE jobs ADD CONSTRAINT jobs_episode_matches_kind CHECK ((kind = 'conflict_verify') = (episode_id IS NOT NULL));
CREATE UNIQUE INDEX jobs_one_verify_per_episode ON jobs (episode_id) WHERE kind = 'conflict_verify';
CREATE INDEX jobs_verify_due ON jobs (created_at) WHERE kind = 'conflict_verify';

-- --- resolutions ----------------------------------------------------------------------------------------------------

CREATE TABLE submission_conflict_resolutions (
    id                 bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    scope              text NOT NULL,
    customer_id        text NOT NULL,
    po_normalized      text NOT NULL,
    intent_id          uuid NOT NULL REFERENCES submission_intents (id),
    case_id            uuid NOT NULL REFERENCES cases (id),
    episode_id         bigint REFERENCES conflict_verify_episodes (id),
    outcome            text NOT NULL CHECK (outcome = 'created'),   -- absence is never proof: no other outcome
    proof_lookup_id    bigint NOT NULL REFERENCES submission_lookup_outcomes (lookup_id),
    order_id           text NOT NULL,
    edge               text NOT NULL CHECK (edge IN ('confirm', 'adjudicate')),
    intent_from        text NOT NULL,
    case_from          text NOT NULL,
    case_to            text NOT NULL,
    actor              text NOT NULL CHECK (actor ~ '^okta:.+$' OR actor = 'dev:local'),
    reason             text NOT NULL CHECK (reason = btrim(reason) AND length(reason) BETWEEN 3 AND 500),
    client_request_id  text NOT NULL CHECK (length(client_request_id) BETWEEN 8 AND 200),
    request_id         text,
    txid               bigint NOT NULL DEFAULT txid_current(),   -- items and evidence join only in this transaction
    created_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (actor, client_request_id),
    UNIQUE (id, intent_id),
    CHECK ((edge = 'adjudicate') = (case_from = case_to))
);
CREATE INDEX submission_conflict_resolutions_by_case ON submission_conflict_resolutions (case_id, id);
CREATE INDEX submission_conflict_resolutions_by_intent ON submission_conflict_resolutions (intent_id);

-- The proof is a verified lookup of the target intent, checked against its command hash and dataset, naming the order.
CREATE FUNCTION submission_conflict_resolutions_bind() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM submission_intents WHERE id = NEW.intent_id AND case_id = NEW.case_id
                   AND scope = NEW.scope AND customer_id = NEW.customer_id AND po_normalized = NEW.po_normalized) THEN
        RAISE EXCEPTION 'a resolution names its intent''s own case and PO identity' USING ERRCODE = 'check_violation';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM submission_lookup_outcomes o JOIN submission_lookups l ON l.id = o.lookup_id
                   JOIN submission_intents i ON i.id = l.intent_id
                   WHERE o.lookup_id = NEW.proof_lookup_id AND l.intent_id = NEW.intent_id
                     AND o.classification = 'FOUND' AND o.verified AND o.order_id = NEW.order_id
                     AND l.checked_sha256 = i.command_sha256 AND l.dataset = i.dataset) THEN
        RAISE EXCEPTION 'a resolution''s proof is a verified lookup of its own intent naming its order'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'submission_conflict_resolutions_proof';
    END IF;
    IF NEW.episode_id IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM conflict_verify_episodes WHERE id = NEW.episode_id AND scope = NEW.scope
            AND customer_id = NEW.customer_id AND po_normalized = NEW.po_normalized) THEN
        RAISE EXCEPTION 'a resolution''s episode is on its own PO identity' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER submission_conflict_resolutions_bind BEFORE INSERT ON submission_conflict_resolutions
    FOR EACH ROW EXECUTE FUNCTION submission_conflict_resolutions_bind();

CREATE TABLE submission_conflict_resolution_items (
    resolution_id  bigint NOT NULL,
    intent_id      uuid NOT NULL,
    conflict_id    bigint NOT NULL UNIQUE REFERENCES submission_conflicts (id),   -- a conflict closes once
    PRIMARY KEY (resolution_id, conflict_id),
    FOREIGN KEY (resolution_id, intent_id) REFERENCES submission_conflict_resolutions (id, intent_id)
);

CREATE FUNCTION submission_conflict_resolution_items_bind() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM submission_conflict_resolutions WHERE id = NEW.resolution_id
                   AND txid = txid_current()) THEN
        RAISE EXCEPTION 'a resolution''s items are written in its own transaction'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'submission_conflict_resolution_items_same_tx';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM submission_conflicts WHERE id = NEW.conflict_id AND intent_id = NEW.intent_id) THEN
        RAISE EXCEPTION 'a resolution closes only conflicts of its own intent' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER submission_conflict_resolution_items_bind BEFORE INSERT ON submission_conflict_resolution_items
    FOR EACH ROW EXECUTE FUNCTION submission_conflict_resolution_items_bind();

CREATE TABLE submission_resolution_evidence (
    id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    resolution_id  bigint NOT NULL,
    intent_id      uuid NOT NULL,
    attempt_id     bigint REFERENCES submission_attempt_outcomes (attempt_id),
    lookup_id      bigint REFERENCES submission_lookup_outcomes (lookup_id),
    role           text NOT NULL CHECK (role IN ('proof', 'corroborates', 'set_aside')),
    FOREIGN KEY (resolution_id, intent_id) REFERENCES submission_conflict_resolutions (id, intent_id),
    CHECK (num_nonnulls(attempt_id, lookup_id) = 1),
    CHECK (role <> 'proof' OR lookup_id IS NOT NULL),
    UNIQUE (resolution_id, attempt_id),
    UNIQUE (resolution_id, lookup_id)
);
CREATE INDEX submission_resolution_evidence_set_aside_attempts ON submission_resolution_evidence (attempt_id)
    WHERE role = 'set_aside';
CREATE INDEX submission_resolution_evidence_set_aside_lookups ON submission_resolution_evidence (lookup_id)
    WHERE role = 'set_aside';

-- Each role is what the answer can be, never a choice: the proof is the resolution's own; a corroborating answer is a
-- verified receipt of the same order; an answer set aside is a rejection or a receipt that does not verify. A verified
-- receipt of another order fits no role, so no resolution can be written while one exists.
CREATE FUNCTION submission_resolution_evidence_bind() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    r record;
    a record;
BEGIN
    SELECT * INTO r FROM submission_conflict_resolutions WHERE id = NEW.resolution_id;
    IF r.txid IS DISTINCT FROM txid_current() THEN
        RAISE EXCEPTION 'a resolution''s evidence is written in its own transaction' USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.attempt_id IS NOT NULL THEN
        SELECT o.classification, o.verified, o.order_id, at.intent_id INTO a
        FROM submission_attempt_outcomes o JOIN submission_attempts at ON at.id = o.attempt_id
        WHERE o.attempt_id = NEW.attempt_id;
    ELSE
        SELECT o.classification, o.verified, o.order_id, l.intent_id INTO a
        FROM submission_lookup_outcomes o JOIN submission_lookups l ON l.id = o.lookup_id
        WHERE o.lookup_id = NEW.lookup_id;
    END IF;
    IF a.intent_id IS DISTINCT FROM r.intent_id OR NEW.intent_id IS DISTINCT FROM r.intent_id THEN
        RAISE EXCEPTION 'resolution evidence belongs to the resolved intent' USING ERRCODE = 'check_violation';
    END IF;
    IF (NEW.role = 'proof' AND NEW.lookup_id IS DISTINCT FROM r.proof_lookup_id)
       OR (NEW.role = 'corroborates' AND NOT (a.classification IN ('CREATED', 'FOUND') AND a.verified
                                              AND a.order_id = r.order_id))
       OR (NEW.role = 'set_aside' AND NOT (a.classification = 'REJECTED'
                                           OR (a.classification IN ('CREATED', 'FOUND') AND NOT a.verified))) THEN
        RAISE EXCEPTION 'resolution evidence cannot have role %', NEW.role
            USING ERRCODE = 'check_violation', CONSTRAINT = 'submission_resolution_evidence_role';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER submission_resolution_evidence_bind BEFORE INSERT ON submission_resolution_evidence
    FOR EACH ROW EXECUTE FUNCTION submission_resolution_evidence_bind();

-- At commit, a resolution is whole: it closes at least one conflict, names its proof, and every created or rejected
-- answer about the intent has a role. A confirming resolution also confirmed the intent by that proof and moved the
-- case to submitted. Inserting a resolution alone therefore changes nothing a reader relies on.
CREATE FUNCTION submission_conflict_resolutions_whole() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM submission_conflict_resolution_items WHERE resolution_id = NEW.id) THEN
        RAISE EXCEPTION 'resolution % closes no conflict', NEW.id USING ERRCODE = 'check_violation';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM submission_resolution_evidence WHERE resolution_id = NEW.id AND role = 'proof'
                   AND lookup_id = NEW.proof_lookup_id) THEN
        RAISE EXCEPTION 'resolution % does not record its proof', NEW.id USING ERRCODE = 'check_violation';
    END IF;
    IF EXISTS (SELECT 1 FROM submission_attempt_outcomes o JOIN submission_attempts a ON a.id = o.attempt_id
               WHERE a.intent_id = NEW.intent_id AND o.classification IN ('CREATED', 'REJECTED')
                 AND NOT EXISTS (SELECT 1 FROM submission_resolution_evidence e
                                 WHERE e.resolution_id = NEW.id AND e.attempt_id = o.attempt_id)
                 AND NOT EXISTS (SELECT 1 FROM submission_resolution_evidence e
                                 JOIN submission_conflict_resolutions p ON p.id = e.resolution_id
                                 WHERE e.attempt_id = o.attempt_id AND e.role = 'set_aside' AND p.id <> NEW.id))
       OR EXISTS (SELECT 1 FROM submission_lookup_outcomes o JOIN submission_lookups l ON l.id = o.lookup_id
                  WHERE l.intent_id = NEW.intent_id AND o.classification = 'FOUND'
                    AND NOT EXISTS (SELECT 1 FROM submission_resolution_evidence e
                                    WHERE e.resolution_id = NEW.id AND e.lookup_id = o.lookup_id)
                    AND NOT EXISTS (SELECT 1 FROM submission_resolution_evidence e
                                    JOIN submission_conflict_resolutions p ON p.id = e.resolution_id
                                    WHERE e.lookup_id = o.lookup_id AND e.role = 'set_aside' AND p.id <> NEW.id)) THEN
        RAISE EXCEPTION 'resolution % leaves an answer about its intent unaccounted for', NEW.id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'submission_conflict_resolutions_accounted';
    END IF;
    IF NEW.edge = 'confirm' AND NOT EXISTS (
            SELECT 1 FROM submission_intents i JOIN cases c ON c.id = i.case_id
            WHERE i.id = NEW.intent_id AND i.status = 'confirmed' AND i.confirmed_lookup_id = NEW.proof_lookup_id
              AND c.status = 'submitted') THEN
        RAISE EXCEPTION 'resolution % did not confirm its intent by its proof', NEW.id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER submission_conflict_resolutions_whole AFTER INSERT ON submission_conflict_resolutions
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION submission_conflict_resolutions_whole();

CREATE FUNCTION open_submission_conflicts(p_scope text, p_customer_id text, p_po_normalized text)
RETURNS TABLE (id bigint) LANGUAGE sql STABLE AS $$
    SELECT c.id FROM submission_conflicts c
    WHERE c.scope = p_scope AND c.customer_id = p_customer_id AND c.po_normalized = p_po_normalized
      AND NOT EXISTS (SELECT 1 FROM submission_conflict_resolution_items r WHERE r.conflict_id = c.id)
    ORDER BY c.id
$$;

-- --- the case edge --------------------------------------------------------------------------------------------------

INSERT INTO case_transitions (from_status, to_status) VALUES ('submission_hold', 'submitted');

-- cases_transition (0014) already requires the latest intent to be confirmed for any move to submitted. Leaving
-- submission_hold for submitted also needs a confirming resolution of that intent, written in this transaction, whose
-- proof is the intent's confirmation. No other hold is released this way.
CREATE FUNCTION cases_resolution_edge() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    li record;
BEGIN
    SELECT * INTO li FROM submission_intents WHERE case_id = OLD.id ORDER BY created_at DESC LIMIT 1;
    IF NOT EXISTS (SELECT 1 FROM submission_conflict_resolutions WHERE intent_id = li.id AND edge = 'confirm'
                   AND txid = txid_current() AND proof_lookup_id = li.confirmed_lookup_id) THEN
        RAISE EXCEPTION 'case % leaves submission_hold for submitted only with a resolution confirming its intent',
            OLD.id USING ERRCODE = 'check_violation', CONSTRAINT = 'cases_hold_submitted_resolution';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER cases_resolution_edge BEFORE UPDATE OF status ON cases
    FOR EACH ROW WHEN (OLD.status = 'submission_hold' AND NEW.status = 'submitted')
    EXECUTE FUNCTION cases_resolution_edge();

-- --- request replays ------------------------------------------------------------------------------------------------

-- A request id names one request (verify, renew or resolve) by one actor. The stored result is returned on an exact
-- retry; any other request under the same id is refused. Refusals, including an unresolved evaluation, write nothing.
CREATE TABLE conflict_requests (
    actor              text NOT NULL CHECK (actor ~ '^okta:.+$' OR actor = 'dev:local'),
    client_request_id  text NOT NULL CHECK (length(client_request_id) BETWEEN 8 AND 200),
    action             text NOT NULL CHECK (action IN ('verify', 'renew', 'resolve')),
    fingerprint        char(64) NOT NULL,
    scope              text NOT NULL,
    intent_id          uuid NOT NULL REFERENCES submission_intents (id),
    status             integer NOT NULL,
    result             jsonb NOT NULL,
    request_id         text,
    created_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (actor, client_request_id)
);

-- --- append-only ----------------------------------------------------------------------------------------------------

DO $$
DECLARE
    t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['conflict_verify_episodes', 'submission_conflict_resolutions',
                             'submission_conflict_resolution_items', 'submission_resolution_evidence',
                             'conflict_requests']
    LOOP
        EXECUTE format('CREATE TRIGGER %I BEFORE UPDATE OR DELETE ON %I FOR EACH ROW EXECUTE FUNCTION refuse_change()',
                       t || '_immutable', t);
        EXECUTE format('CREATE TRIGGER %I BEFORE TRUNCATE ON %I FOR EACH STATEMENT EXECUTE FUNCTION refuse_truncate()',
                       t || '_no_truncate', t);
    END LOOP;
END $$;
