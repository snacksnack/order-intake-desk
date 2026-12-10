-- RC1-749: recover failed or uncertain submissions (ADR 0021). Lookups are evidence like attempt outcomes; terminal
-- intent states point at the persisted evidence that justifies them; retries and exhaustion live on the job; a
-- manual resume is recorded once per hold; contradictory evidence is recorded as a conflict and never deleted.
--
-- Lock order (unchanged from 0010): job row, then intent row, then case row. Every evidence insert, applied or not,
-- holds the intent row FOR UPDATE, so evidence and the decisions that read it are serialized per intent.

-- --- jobs: exhausted, the budget window, and the destination's own wait --------------------------------------------

ALTER TABLE jobs DROP CONSTRAINT jobs_state_check;
ALTER TABLE jobs ADD CONSTRAINT jobs_state_check CHECK (state IN ('queued', 'running', 'done', 'held',
                                                                  'retry_scheduled', 'exhausted'));
ALTER TABLE jobs ADD CONSTRAINT jobs_exhausted_is_submit CHECK (state <> 'exhausted' OR kind = 'submit');
-- The current budget window starts at its first claim (set by the claim, cleared by a manual resume), so crashes
-- before any attempt still run the window's clock.
ALTER TABLE jobs ADD COLUMN window_started_at timestamptz;
ALTER TABLE jobs ADD COLUMN window_claims integer NOT NULL DEFAULT 0;
-- The earliest time the destination allows another request (Retry-After): its actual deadline, never shortened. A
-- resume never schedules before it. A wait no timestamp can hold (or one whose length was not recorded) is kept as
-- unresolved, and an ordinary resume refuses it.
ALTER TABLE jobs ADD COLUMN remote_not_before timestamptz;
ALTER TABLE jobs ADD COLUMN remote_wait_unresolved boolean NOT NULL DEFAULT false;
UPDATE jobs SET window_claims = attempts WHERE kind = 'submit';
CREATE INDEX jobs_retry_due ON jobs (not_before) WHERE state = 'retry_scheduled';

-- --- attempt outcomes: what the receipt was checked against, and the typed Retry-After problem ---------------------

ALTER TABLE submission_attempt_outcomes ADD COLUMN checked_sha256 char(64);
ALTER TABLE submission_attempt_outcomes ADD COLUMN checked_dataset text;
ALTER TABLE submission_attempt_outcomes ADD COLUMN retry_after_problem text
    CHECK (retry_after_problem IN ('ABSENT', 'UNUSABLE', 'TOO_LONG'));
-- TOO_LONG: the destination's deadline when representable (NULL with TOO_LONG = unrepresentable, unresolved).
ALTER TABLE submission_attempt_outcomes ADD COLUMN retry_until timestamptz;

-- New outcomes name the command hash and dataset Harbor checked the receipt against, and they must be the intent's.
CREATE FUNCTION submission_outcomes_checked() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM submission_attempts WHERE id = NEW.attempt_id) THEN
        RETURN NEW;   -- the foreign key refuses it
    END IF;
    IF NEW.checked_sha256 IS NULL OR NEW.checked_dataset IS NULL OR NOT EXISTS (
            SELECT 1 FROM submission_attempts a JOIN submission_intents i ON i.id = a.intent_id
            WHERE a.id = NEW.attempt_id AND i.command_sha256 = NEW.checked_sha256
              AND i.dataset = NEW.checked_dataset) THEN
        RAISE EXCEPTION 'outcome of attempt % was not checked against its intent''s command hash and dataset',
            NEW.attempt_id USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER submission_outcomes_checked BEFORE INSERT ON submission_attempt_outcomes
    FOR EACH ROW EXECUTE FUNCTION submission_outcomes_checked();

-- --- lookups by external reference: authorized before the call, answered after ------------------------------------

-- One row per authorized lookup, committed before the HTTP request (like an attempt), naming the budget window it
-- counts against. A worker killed after the request still consumed the budget: the row exists without an answer.
CREATE TABLE submission_lookups (
    id                 bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    intent_id          uuid NOT NULL REFERENCES submission_intents (id),
    job_id             bigint NOT NULL REFERENCES jobs (id),
    fencing_token      bigint NOT NULL,
    window_started_at  timestamptz NOT NULL,   -- the job's budget window this lookup counts against
    dataset            text NOT NULL,
    external_ref       text NOT NULL,
    checked_sha256     char(64) NOT NULL,
    authorized_at      timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (job_id, fencing_token),            -- one lookup per claim
    UNIQUE (id, fencing_token)
);
CREATE INDEX submission_lookups_by_window ON submission_lookups (intent_id, window_started_at);
CREATE TRIGGER submission_lookups_immutable BEFORE UPDATE OR DELETE ON submission_lookups
    FOR EACH ROW EXECUTE FUNCTION refuse_change();

CREATE FUNCTION submission_lookups_match_intent() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM submission_intents WHERE id = NEW.intent_id AND dataset = NEW.dataset
                   AND external_ref = NEW.external_ref AND command_sha256 = NEW.checked_sha256) THEN
        RAISE EXCEPTION 'lookup does not name intent %''s dataset, reference and command hash', NEW.intent_id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER submission_lookups_match_intent BEFORE INSERT ON submission_lookups
    FOR EACH ROW EXECUTE FUNCTION submission_lookups_match_intent();

-- What the lookup answered: at most one row per lookup, never changed. Evidence, never proof of absence.
CREATE TABLE submission_lookup_outcomes (
    lookup_id         bigint PRIMARY KEY,
    fencing_token     bigint NOT NULL,
    classification    text NOT NULL CHECK (classification IN ('FOUND', 'NOT_VISIBLE', 'UNKNOWN')),
    http_status       integer,
    detail            text,
    response          jsonb,
    response_raw      text CHECK (length(response_raw) <= 65536),
    receipt_problems  jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(receipt_problems) = 'array'),
    verified          boolean NOT NULL,
    order_id          text,
    applied           boolean NOT NULL,
    finished_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (lookup_id, fencing_token) REFERENCES submission_lookups (id, fencing_token),
    CHECK (NOT verified OR (classification = 'FOUND' AND receipt_problems = '[]' AND order_id IS NOT NULL))
);
CREATE TRIGGER submission_lookup_outcomes_immutable BEFORE UPDATE OR DELETE ON submission_lookup_outcomes
    FOR EACH ROW EXECUTE FUNCTION refuse_change();

-- --- terminal intent states point at their evidence -----------------------------------------------------------------

ALTER TABLE submission_intents ADD COLUMN confirmed_attempt_id bigint REFERENCES submission_attempt_outcomes (attempt_id);
ALTER TABLE submission_intents ADD COLUMN confirmed_lookup_id bigint REFERENCES submission_lookup_outcomes (lookup_id);
ALTER TABLE submission_intents ADD COLUMN rejected_attempt_id bigint REFERENCES submission_attempt_outcomes (attempt_id);

-- Backfill before the new guard exists (the 0009 guard does not look at these columns).
UPDATE submission_intents i SET confirmed_attempt_id = (
    SELECT o.attempt_id FROM submission_attempt_outcomes o JOIN submission_attempts a ON a.id = o.attempt_id
    WHERE a.intent_id = i.id AND o.verified AND o.applied ORDER BY a.attempt_no DESC LIMIT 1)
WHERE status = 'confirmed';
UPDATE submission_intents SET rejected_attempt_id = (no_create_proof ->> 'attempt_id')::bigint
WHERE status = 'rejected_no_create';

ALTER TABLE submission_intents ADD CONSTRAINT submission_intents_confirmed_has_evidence
    CHECK ((status = 'confirmed') = (num_nonnulls(confirmed_attempt_id, confirmed_lookup_id) = 1));
ALTER TABLE submission_intents ADD CONSTRAINT submission_intents_rejected_has_evidence
    CHECK ((status = 'rejected_no_create') = (rejected_attempt_id IS NOT NULL));

CREATE OR REPLACE FUNCTION submission_intents_guard() RETURNS trigger LANGUAGE plpgsql AS $$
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
    IF (OLD.confirmed_attempt_id IS NOT NULL AND NEW.confirmed_attempt_id IS DISTINCT FROM OLD.confirmed_attempt_id)
       OR (OLD.confirmed_lookup_id IS NOT NULL AND NEW.confirmed_lookup_id IS DISTINCT FROM OLD.confirmed_lookup_id)
       OR (OLD.rejected_attempt_id IS NOT NULL AND NEW.rejected_attempt_id IS DISTINCT FROM OLD.rejected_attempt_id)
    THEN
        RAISE EXCEPTION 'the evidence behind a terminal intent is never changed'
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    IF NEW.status IS DISTINCT FROM OLD.status AND (OLD.status, NEW.status) NOT IN (
            ('pending', 'dispatching'),
            ('dispatching', 'outcome_unknown'), ('dispatching', 'confirmed'), ('dispatching', 'rejected_no_create'),
            ('outcome_unknown', 'dispatching'), ('outcome_unknown', 'confirmed'),
            ('outcome_unknown', 'rejected_no_create')) THEN
        RAISE EXCEPTION 'submission intent % -> % is not allowed', OLD.status, NEW.status
            USING ERRCODE = 'check_violation';
    END IF;
    -- Confirmation: a verified receipt (create answer or lookup) of THIS intent, checked against its command hash
    -- and dataset.
    IF NEW.status = 'confirmed' AND OLD.status <> 'confirmed' THEN
        IF NEW.confirmed_attempt_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM submission_attempt_outcomes o JOIN submission_attempts a ON a.id = o.attempt_id
                WHERE o.attempt_id = NEW.confirmed_attempt_id AND a.intent_id = NEW.id AND o.verified
                  AND o.classification = 'CREATED' AND o.checked_sha256 = NEW.command_sha256
                  AND o.checked_dataset = NEW.dataset) THEN
            RAISE EXCEPTION 'intent % confirmation does not name a verified receipt of its own', NEW.id
                USING ERRCODE = 'check_violation';
        END IF;
        IF NEW.confirmed_lookup_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM submission_lookup_outcomes o JOIN submission_lookups l ON l.id = o.lookup_id
                WHERE o.lookup_id = NEW.confirmed_lookup_id AND l.intent_id = NEW.id AND o.verified
                  AND l.checked_sha256 = NEW.command_sha256 AND l.dataset = NEW.dataset) THEN
            RAISE EXCEPTION 'intent % confirmation does not name a verified lookup of its own', NEW.id
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    -- No-create rejection: a REJECTED answer to one of THIS intent's attempts, the same one the proof names.
    IF NEW.status = 'rejected_no_create' AND OLD.status <> 'rejected_no_create' AND NOT EXISTS (
            SELECT 1 FROM submission_attempt_outcomes o JOIN submission_attempts a ON a.id = o.attempt_id
            WHERE o.attempt_id = NEW.rejected_attempt_id AND a.intent_id = NEW.id AND o.classification = 'REJECTED'
              AND (NEW.no_create_proof ->> 'attempt_id')::bigint = o.attempt_id) THEN
        RAISE EXCEPTION 'intent % rejection does not name its own REJECTED answer', NEW.id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;

-- --- conflicts: contradictory evidence, recorded and never cleared here -----------------------------------------------

-- One row per piece of evidence that revealed a contradiction. An open conflict on a PO identity blocks approval of
-- that PO (the intent keeps its receipt and its uniqueness reservation). Resolving one is an operator story (RC1-750).
CREATE TABLE submission_conflicts (
    id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    intent_id      uuid NOT NULL REFERENCES submission_intents (id),
    case_id        uuid NOT NULL REFERENCES cases (id),
    scope          text NOT NULL,
    customer_id    text NOT NULL,
    po_normalized  text NOT NULL,
    intent_status  text NOT NULL,
    codes          jsonb NOT NULL CHECK (jsonb_typeof(codes) = 'array' AND jsonb_array_length(codes) > 0),
    evidence       jsonb NOT NULL,       -- {"outcomes": [attempt ids], "lookups": [lookup ids]}
    trigger_ref    text NOT NULL,        -- the evidence row whose arrival revealed it: outcome:<id> | lookup:<id>
    detected_by    text NOT NULL,
    created_at     timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (intent_id, trigger_ref)
);
CREATE INDEX submission_conflicts_by_identity ON submission_conflicts (scope, customer_id, po_normalized);
CREATE TRIGGER submission_conflicts_immutable BEFORE UPDATE OR DELETE ON submission_conflicts
    FOR EACH ROW EXECUTE FUNCTION refuse_change();

-- --- manual resumes: once per hold, by a person, with a reason ------------------------------------------------------

CREATE TABLE submission_resumes (
    id                 bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    intent_id          uuid NOT NULL REFERENCES submission_intents (id),
    job_id             bigint NOT NULL REFERENCES jobs (id),
    held_token         bigint NOT NULL,   -- the job's fencing token while held: one resume per hold
    actor              text NOT NULL CHECK (actor ~ '^okta:.+$' OR actor = 'dev:local'),
    client_request_id  text NOT NULL CHECK (length(client_request_id) BETWEEN 8 AND 200),
    reason             text NOT NULL CHECK (length(btrim(reason)) BETWEEN 3 AND 500),
    hold_reason        text NOT NULL,
    case_from          text NOT NULL,
    case_to            text NOT NULL,
    not_before         timestamptz NOT NULL,
    created_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (job_id, held_token),
    UNIQUE (actor, client_request_id)
);
CREATE TRIGGER submission_resumes_immutable BEFORE UPDATE OR DELETE ON submission_resumes
    FOR EACH ROW EXECUTE FUNCTION refuse_change();

-- --- case edges and their evidence ----------------------------------------------------------------------------------

INSERT INTO case_transitions (from_status, to_status) VALUES
    ('outcome_unknown', 'submitted'),
    ('outcome_unknown', 'submission_rejected'),
    ('outcome_unknown', 'submission_hold'),
    ('submission_hold', 'approved'),          -- manual resume, intent still pending
    ('submission_hold', 'submitting'),        -- manual resume, every attempt proven not created
    ('submission_hold', 'outcome_unknown');   -- manual resume, reconcile first

-- 0009's trigger, plus: a case enters submitted only with a confirmed intent, submission_rejected only when its
-- latest intent is rejected_no_create, and leaves submission_hold only to the state its intent supports. Terminal
-- intent states themselves require persisted evidence (above), so no status change can stand in for evidence.
CREATE OR REPLACE FUNCTION cases_transition() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    raw text := current_setting('harbor.transition', true);
    ctx jsonb;
    latest text;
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
    IF NEW.status IN ('submitted', 'submission_rejected') OR OLD.status = 'submission_hold' THEN
        SELECT status INTO latest FROM submission_intents WHERE case_id = OLD.id ORDER BY created_at DESC LIMIT 1;
        IF (NEW.status = 'submitted' AND latest IS DISTINCT FROM 'confirmed')
           OR (NEW.status = 'submission_rejected' AND latest IS DISTINCT FROM 'rejected_no_create')
           OR (NEW.status = 'approved' AND latest IS DISTINCT FROM 'pending')
           OR (NEW.status = 'submitting' AND latest IS DISTINCT FROM 'dispatching')
           OR (OLD.status = 'submission_hold' AND NEW.status = 'outcome_unknown'
               AND (latest IS NULL OR latest NOT IN ('dispatching', 'outcome_unknown'))) THEN
            RAISE EXCEPTION 'case % status % -> %: the submission intent is %', OLD.id, OLD.status, NEW.status,
                coalesce(latest, 'absent') USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    INSERT INTO case_events (case_id, from_status, to_status, actor, reason, ref)
    VALUES (OLD.id, OLD.status, NEW.status, ctx ->> 'actor', ctx ->> 'reason', COALESCE(ctx -> 'ref', '{}'));
    PERFORM set_config('harbor.transition', '', true);
    RETURN NEW;
END $$;

-- --- throttles 0010 left without a schedule ------------------------------------------------------------------------

-- A NULL not_before had two meanings in 0010, told apart by the outcome's recorded reason: Retry-After absent or
-- unusable (back off: first step after the answer), or a wait above 86,400 s (the destination asked for more than the
-- budget allows: exhausted now, the case held with the outcome known as not created). 0010 did not record how long
-- that wait was, so it is kept as an unresolved wait: never assumed to be a day, never bypassed by an ordinary resume.
-- A function so tests can run it on rows shaped like 0010's (tests/integration/test_submit_recovery.py).
CREATE FUNCTION submission_backfill_unscheduled_throttles(actor text) RETURNS integer LANGUAGE plpgsql AS $$
DECLARE
    r record;
    n integer := 0;
BEGIN
    FOR r IN
        SELECT j.id AS job_id, j.case_id, j.intent_id, o.detail, o.finished_at
        FROM jobs j
        LEFT JOIN LATERAL (SELECT o.detail, o.finished_at FROM submission_attempts a
                           JOIN submission_attempt_outcomes o ON o.attempt_id = a.id
                           WHERE a.intent_id = j.intent_id ORDER BY a.attempt_no DESC LIMIT 1) o ON true
        WHERE j.state = 'retry_scheduled' AND j.not_before IS NULL
        FOR UPDATE OF j
    LOOP
        n := n + 1;
        IF r.detail LIKE 'Retry-After above %' THEN
            UPDATE jobs SET state = 'exhausted', hold_reason = 'THROTTLE_EXCEEDS_WINDOW', lease_until = NULL,
                   remote_wait_unresolved = true, updated_at = now()
            WHERE id = r.job_id;
            IF EXISTS (SELECT 1 FROM cases WHERE id = r.case_id AND status = 'submitting') THEN
                PERFORM set_config('harbor.transition', json_build_object(
                    'case_id', r.case_id::text, 'from', 'submitting', 'to', 'submission_hold',
                    'actor', actor, 'reason', 'THROTTLE_EXCEEDS_WINDOW',
                    'ref', json_build_object('job_id', r.job_id, 'intent_id', r.intent_id,
                                             'remote_outcome', 'not_created'))::text, true);
                UPDATE cases SET status = 'submission_hold' WHERE id = r.case_id;
            END IF;
        ELSE
            UPDATE jobs SET not_before = COALESCE(r.finished_at, updated_at) + interval '5 seconds', updated_at = now()
            WHERE id = r.job_id;
        END IF;
    END LOOP;
    RETURN n;
END $$;

SELECT submission_backfill_unscheduled_throttles('migration:0011');
ALTER TABLE jobs ADD CONSTRAINT jobs_retry_has_time CHECK (state <> 'retry_scheduled' OR not_before IS NOT NULL);
