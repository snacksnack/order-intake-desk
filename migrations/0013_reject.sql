-- RC1-764: a reviewer rejects an unsubmitted case and releases its PO (ADR 0023; PRD section 4, AP-05, section 11).
--
-- The rejection record, the cancelled jobs, the identity release and the case edge are written in one transaction.
-- Lock order (unchanged): job rows, then intent rows (a rejectable case has no open intent, so none), then the case
-- row, then the identity key. Every row the rejection cites is bound to the rejected case by a composite key.

-- --- keys the new references bind to --------------------------------------------------------------------------------

ALTER TABLE case_reopenings ADD CONSTRAINT case_reopenings_id_case UNIQUE (id, case_id);
ALTER TABLE revisions ADD CONSTRAINT revisions_case_id_reopening UNIQUE (case_id, id, reopening_id);

-- --- rejections: one per case, never changed -------------------------------------------------------------------------

-- `revision_id` is the current revision the reviewer rejected (a draft); the pre-draft holds have none. `identity` is
-- what the release did (role it left, the key, the released link, the promoted case). `reopening_id` and
-- `carry_forward_revision_id` record a reopening cycle (ADR 0022) that the rejection ended, if any.
CREATE TABLE case_rejections (
    id                         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    case_id                    uuid NOT NULL UNIQUE REFERENCES cases (id),
    scope                      text NOT NULL,
    from_status                text NOT NULL CHECK (from_status IN ('draft_ready', 'technical_hold', 'needs_manual')),
    revision_id                bigint,
    reason                     text NOT NULL CHECK (length(btrim(reason)) BETWEEN 3 AND 500),
    actor                      text NOT NULL CHECK (actor ~ '^okta:.+$' OR actor = 'dev:local'),
    client_request_id          text NOT NULL CHECK (length(client_request_id) BETWEEN 8 AND 200),
    fingerprint                char(64) NOT NULL CHECK (fingerprint ~ '^[0-9a-f]{64}$'),
    request_id                 text,
    identity                   jsonb NOT NULL CHECK (jsonb_typeof(identity) = 'object'),
    reopening_id               bigint,
    carry_forward_revision_id  bigint,
    created_at                 timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (actor, client_request_id),
    UNIQUE (id, case_id),
    FOREIGN KEY (case_id, revision_id) REFERENCES revisions (case_id, id),
    FOREIGN KEY (reopening_id, case_id) REFERENCES case_reopenings (id, case_id),
    -- the carry-forward is this case's revision, and the one written for the recorded reopening
    FOREIGN KEY (case_id, carry_forward_revision_id, reopening_id) REFERENCES revisions (case_id, id, reopening_id),
    CHECK ((from_status = 'draft_ready') = (revision_id IS NOT NULL)),
    CHECK (carry_forward_revision_id IS NULL OR reopening_id IS NOT NULL)
);
CREATE TRIGGER case_rejections_immutable BEFORE UPDATE OR DELETE ON case_rejections
    FOR EACH ROW EXECUTE FUNCTION refuse_change();

-- What the record says must be true when it is written: the case is still in the state it names, in its scope; a
-- draft's revision is the current one; the reopening is the case's latest and the carry-forward is exactly the one
-- that reopening has (or none). The record cannot be written for a case it does not describe.
CREATE FUNCTION case_rejections_bind() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    c record;
    head bigint;
    latest bigint;
    cf bigint;
BEGIN
    SELECT status, scope INTO c FROM cases WHERE id = NEW.case_id;
    IF c.status IS DISTINCT FROM NEW.from_status OR c.scope IS DISTINCT FROM NEW.scope THEN
        RAISE EXCEPTION 'rejection of case % does not match its state or scope', NEW.case_id
            USING ERRCODE = 'check_violation';
    END IF;
    SELECT id INTO head FROM revisions WHERE case_id = NEW.case_id ORDER BY number DESC LIMIT 1;
    IF NEW.revision_id IS NOT NULL AND NEW.revision_id IS DISTINCT FROM head THEN
        RAISE EXCEPTION 'rejection of case % must name its current revision', NEW.case_id
            USING ERRCODE = 'check_violation';
    END IF;
    SELECT id INTO latest FROM case_reopenings WHERE case_id = NEW.case_id ORDER BY id DESC LIMIT 1;
    SELECT id INTO cf FROM revisions WHERE reopening_id = latest;
    IF NEW.reopening_id IS DISTINCT FROM latest OR NEW.carry_forward_revision_id IS DISTINCT FROM cf THEN
        RAISE EXCEPTION 'rejection of case % must record its latest reopening and that reopening''s carry-forward',
            NEW.case_id USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER case_rejections_bind BEFORE INSERT ON case_rejections
    FOR EACH ROW EXECUTE FUNCTION case_rejections_bind();

-- --- jobs: cancelled by a rejection of their own case -------------------------------------------------------------------

ALTER TABLE jobs DROP CONSTRAINT jobs_state_check;
ALTER TABLE jobs ADD CONSTRAINT jobs_state_check CHECK (state IN ('queued', 'running', 'done', 'held',
                                                                  'retry_scheduled', 'exhausted', 'cancelled'));
ALTER TABLE jobs ADD COLUMN rejection_id bigint;
ALTER TABLE jobs ADD CONSTRAINT jobs_rejection_same_case FOREIGN KEY (rejection_id, case_id)
    REFERENCES case_rejections (id, case_id);
ALTER TABLE jobs ADD CONSTRAINT jobs_cancelled_has_rejection CHECK ((state = 'cancelled') = (rejection_id IS NOT NULL));
ALTER TABLE jobs ADD CONSTRAINT jobs_cancelled_kind CHECK (state <> 'cancelled' OR kind IN ('extract', 'validate'));

-- Only a queued or held job is cancelled (a running one may finish), and a cancelled job never changes again: no
-- claim, resume or fence can bring it back.
CREATE FUNCTION jobs_cancel_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.state = 'cancelled' THEN
        RAISE EXCEPTION 'job % was cancelled by rejection %; it never changes again', OLD.id, OLD.rejection_id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'jobs_cancelled_final';
    END IF;
    IF NEW.state = 'cancelled' AND OLD.state NOT IN ('queued', 'held') THEN
        RAISE EXCEPTION 'job % is %: only a queued or held job is cancelled', OLD.id, OLD.state
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER jobs_cancel_guard BEFORE UPDATE ON jobs
    FOR EACH ROW EXECUTE FUNCTION jobs_cancel_guard();

-- --- identity: a rejected case releases its PO -----------------------------------------------------------------------

-- `released` keeps the customer and PO it held (history and display), owns nothing and links to nothing.
ALTER TABLE case_identities DROP CONSTRAINT case_identities_role_check;
ALTER TABLE case_identities ADD CONSTRAINT case_identities_role_check
    CHECK (role IN ('none', 'logical', 'linked', 'repeat', 'released'));

-- --- the case edges ---------------------------------------------------------------------------------------------------

INSERT INTO case_transitions (from_status, to_status) VALUES
    ('draft_ready', 'rejected'),
    ('technical_hold', 'rejected'),
    ('needs_manual', 'rejected');

-- 0012's trigger, plus: a case enters `rejected` only with its rejection record for the state it leaves (and, for a
-- draft, its current revision), no open submission intent, no queued or held extract/validate job, and its identity
-- released, with no linked case still pointing at it. All of these are written earlier in the same transaction.
CREATE OR REPLACE FUNCTION cases_transition() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    raw text := current_setting('harbor.transition', true);
    ctx jsonb;
    latest text;
    li record;
    rj record;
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
    IF NEW.status IN ('submitted', 'submission_rejected') OR OLD.status IN ('submission_hold', 'submission_rejected')
    THEN
        SELECT status INTO latest FROM submission_intents WHERE case_id = OLD.id ORDER BY created_at DESC LIMIT 1;
        IF (NEW.status = 'submitted' AND latest IS DISTINCT FROM 'confirmed')
           OR (NEW.status = 'submission_rejected' AND latest IS DISTINCT FROM 'rejected_no_create')
           OR (OLD.status = 'submission_hold' AND NEW.status = 'approved' AND latest IS DISTINCT FROM 'pending')
           OR (OLD.status = 'submission_hold' AND NEW.status = 'submitting' AND latest IS DISTINCT FROM 'dispatching')
           OR (OLD.status = 'submission_hold' AND NEW.status = 'outcome_unknown'
               AND (latest IS NULL OR latest NOT IN ('dispatching', 'outcome_unknown'))) THEN
            RAISE EXCEPTION 'case % status % -> %: the submission intent is %', OLD.id, OLD.status, NEW.status,
                coalesce(latest, 'absent') USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    IF OLD.status = 'submission_rejected' AND NEW.status = 'draft_ready' THEN
        SELECT * INTO li FROM submission_intents WHERE case_id = OLD.id ORDER BY created_at DESC LIMIT 1;
        IF li.status IS DISTINCT FROM 'rejected_no_create'
           OR NOT EXISTS (SELECT 1 FROM case_reopenings WHERE intent_id = li.id) THEN
            RAISE EXCEPTION 'case % reopens only with a reopening record for its rejected intent', OLD.id
                USING ERRCODE = 'check_violation';
        END IF;
        PERFORM identity_xact_lock(li.scope, li.customer_id, li.po_normalized);
        IF EXISTS (SELECT 1 FROM submission_conflicts WHERE scope = li.scope AND customer_id = li.customer_id
                   AND po_normalized = li.po_normalized) THEN
            RAISE EXCEPTION 'case % cannot reopen: a submission conflict is open on its PO', OLD.id
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    IF NEW.status = 'rejected' THEN
        SELECT * INTO rj FROM case_rejections WHERE case_id = OLD.id;
        IF rj.id IS NULL OR rj.from_status IS DISTINCT FROM OLD.status THEN
            RAISE EXCEPTION 'case % is rejected only with its rejection record', OLD.id
                USING ERRCODE = 'check_violation', CONSTRAINT = 'cases_rejected_has_record';
        END IF;
        IF OLD.status = 'draft_ready' AND rj.revision_id IS DISTINCT FROM
                (SELECT id FROM revisions WHERE case_id = OLD.id ORDER BY number DESC LIMIT 1) THEN
            RAISE EXCEPTION 'case % rejection does not name its current revision', OLD.id
                USING ERRCODE = 'check_violation', CONSTRAINT = 'cases_rejected_current_revision';
        END IF;
        IF EXISTS (SELECT 1 FROM submission_intents WHERE case_id = OLD.id AND status <> 'rejected_no_create') THEN
            RAISE EXCEPTION 'case % has an open or confirmed submission: it is not unsubmitted', OLD.id
                USING ERRCODE = 'check_violation', CONSTRAINT = 'cases_rejected_unsubmitted';
        END IF;
        IF EXISTS (SELECT 1 FROM jobs WHERE case_id = OLD.id AND kind IN ('extract', 'validate')
                   AND state IN ('queued', 'held')) THEN
            RAISE EXCEPTION 'case % still has a queued or held job', OLD.id
                USING ERRCODE = 'check_violation', CONSTRAINT = 'cases_rejected_jobs_cancelled';
        END IF;
        IF EXISTS (SELECT 1 FROM case_identities WHERE case_id = OLD.id AND role IN ('logical', 'linked'))
           OR EXISTS (SELECT 1 FROM case_identities WHERE logical_case_id = OLD.id AND role = 'linked') THEN
            RAISE EXCEPTION 'case % has not released its PO', OLD.id
                USING ERRCODE = 'check_violation', CONSTRAINT = 'cases_rejected_identity_released';
        END IF;
    END IF;
    INSERT INTO case_events (case_id, from_status, to_status, actor, reason, ref)
    VALUES (OLD.id, OLD.status, NEW.status, ctx ->> 'actor', ctx ->> 'reason', COALESCE(ctx -> 'ref', '{}'));
    PERFORM set_config('harbor.transition', '', true);
    RETURN NEW;
END $$;
