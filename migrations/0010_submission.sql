-- RC1-748: the submission worker (ADR 0020). Dispatch evidence is append-only: an attempt row is committed before
-- the HTTP call, its outcome row after. Case edges for submission, a submission hold with no way back to extraction,
-- and a retry-scheduled job state that only RC1-749 acts on.
--
-- Lock order for every submission transaction: the job row (harbor.submission_jobs.fence, FOR UPDATE), then the
-- intent row (FOR UPDATE), then the case row (harbor.states.transition, FOR NO KEY UPDATE). Approval creates the
-- intent and the job in the transaction that locks the case, so no submission transaction can see them earlier.

-- --- case state ----------------------------------------------------------------------------------------------------

ALTER TABLE cases DROP CONSTRAINT cases_status_check;
ALTER TABLE cases ADD CONSTRAINT cases_status_check CHECK (status IN (
    'received', 'extracting', 'draft_ready', 'technical_hold', 'needs_manual',
    'approved', 'submitting', 'outcome_unknown', 'submitted', 'rejected', 'submission_rejected', 'linked_repeat',
    'submission_hold'));

-- submission_hold has no outgoing edge here: resuming it is RC1-749/750, and it never leads back to extraction
-- (technical_hold -> received is the extraction resume, which is why a submission never uses technical_hold).
INSERT INTO case_transitions (from_status, to_status) VALUES
    ('approved', 'submitting'),
    ('approved', 'submission_hold'),          -- refused before any call: nothing was sent
    ('submitting', 'submitted'),
    ('submitting', 'submission_rejected'),
    ('submitting', 'outcome_unknown'),
    ('submitting', 'submission_hold');

-- --- jobs ----------------------------------------------------------------------------------------------------------

-- retry_scheduled: the destination proved nothing was created and asked us to wait (429). RC1-749 runs it again
-- after not_before with the same key; until then no claim picks it up.
ALTER TABLE jobs DROP CONSTRAINT jobs_state_check;
ALTER TABLE jobs ADD CONSTRAINT jobs_state_check CHECK (state IN ('queued', 'running', 'done', 'held',
                                                                  'retry_scheduled'));
ALTER TABLE jobs ADD COLUMN not_before timestamptz;
ALTER TABLE jobs ADD CONSTRAINT jobs_retry_is_submit CHECK (state <> 'retry_scheduled' OR kind = 'submit');
-- (job id, fencing token) names one claim; attempts and outcomes are bound to it.
ALTER TABLE jobs ADD CONSTRAINT jobs_id_token UNIQUE (id, fencing_token);

-- --- attempts ------------------------------------------------------------------------------------------------------

-- One row per authorized dispatch, committed before the HTTP call. It proves the call was authorized and may have
-- happened, not that any byte reached the destination.
CREATE TABLE submission_attempts (
    id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    intent_id        uuid NOT NULL REFERENCES submission_intents (id),
    attempt_no       integer NOT NULL CHECK (attempt_no >= 1),
    job_id           bigint NOT NULL REFERENCES jobs (id),
    fencing_token    bigint NOT NULL,
    idempotency_key  text NOT NULL,
    command_sha256   char(64) NOT NULL,
    body_sha256      char(64) NOT NULL,   -- SHA-256 of the exact bytes authorized for sending
    started_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (intent_id, attempt_no),
    UNIQUE (job_id, fencing_token),       -- one dispatch per claim
    UNIQUE (id, fencing_token),
    CHECK (body_sha256 = command_sha256)  -- the bytes sent are the bytes approved
);
CREATE TRIGGER submission_attempts_immutable BEFORE UPDATE OR DELETE ON submission_attempts
    FOR EACH ROW EXECUTE FUNCTION refuse_change();

-- An attempt carries its intent's key and command hash, never another.
CREATE FUNCTION submission_attempts_match_intent() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM submission_intents WHERE id = NEW.intent_id
                   AND idempotency_key = NEW.idempotency_key AND command_sha256 = NEW.command_sha256) THEN
        RAISE EXCEPTION 'attempt key or command hash differs from intent %', NEW.intent_id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER submission_attempts_match_intent BEFORE INSERT ON submission_attempts
    FOR EACH ROW EXECUTE FUNCTION submission_attempts_match_intent();

-- What the destination answered for one attempt: at most one row, never changed. `applied` is true when it was
-- written in the fenced transaction that moved the intent and the case; false when the claim had been taken over
-- and the answer is kept only as evidence for reconciliation (RC1-749).
CREATE TABLE submission_attempt_outcomes (
    attempt_id        bigint PRIMARY KEY,
    fencing_token     bigint NOT NULL,
    classification    text NOT NULL CHECK (classification IN
                          ('CREATED', 'REJECTED', 'CONFLICT', 'THROTTLED', 'INVALID', 'UNKNOWN')),
    http_status       integer,
    replayed          boolean NOT NULL,
    retry_after       numeric CHECK (retry_after IS NULL OR retry_after >= 0),
    detail            text,
    response          jsonb,
    -- The response text when `response` is absent or not a faithful copy (not JSON, not an object, a non-finite
    -- number or a NUL replaced). Bounded; invalid UTF-8 and NUL replaced so it can always be stored.
    response_raw      text CHECK (length(response_raw) <= 65536),
    receipt_problems  jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(receipt_problems) = 'array'),
    verified          boolean NOT NULL,
    order_id          text,
    applied           boolean NOT NULL,
    finished_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (attempt_id, fencing_token) REFERENCES submission_attempts (id, fencing_token),
    CHECK (NOT verified OR (classification = 'CREATED' AND receipt_problems = '[]' AND order_id IS NOT NULL))
);
CREATE TRIGGER submission_attempt_outcomes_immutable BEFORE UPDATE OR DELETE ON submission_attempt_outcomes
    FOR EACH ROW EXECUTE FUNCTION refuse_change();
