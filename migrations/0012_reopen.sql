-- RC1-767: reopen review after a verified no-create rejection (ADR 0022; PRD SU-07, section 11, AT-25).
--
-- A rejected_no_create intent invalidates its approval through an append-only record, in the transaction that records
-- the rejection, and the case returns to review (submission_rejected -> draft_ready) unless a submission conflict is
-- open on the PO identity. A replacement needs an explicit carry-forward revision that cites the rejection, then a new
-- approval, a new intent and a new key under the same external reference. Approvals stay UNIQUE (revision_id).
--
-- Lock order, everywhere: job row, then intent row, then case row, then the identity key (advisory, last). Every
-- function and trigger below that reads or writes submission_conflicts for an identity takes that identity's lock
-- first, so a conflict and a reopening, an approval or a dispatch cannot interleave: whichever takes the key first,
-- the other sees its result.

-- --- the identity lock, in one place -------------------------------------------------------------------------------

-- harbor.identity.lock_keys calls this too, so the application and the triggers take the same lock.
CREATE FUNCTION identity_xact_lock(p_scope text, p_customer_id text, p_po_normalized text) RETURNS void
LANGUAGE sql AS $$
    SELECT pg_advisory_xact_lock(hashtextextended(
        json_build_array('identity', p_scope, p_customer_id, p_po_normalized)::text, 745))
$$;

-- --- keys the new tables bind to ------------------------------------------------------------------------------------

ALTER TABLE approvals ADD CONSTRAINT approvals_id_revision UNIQUE (id, revision_id);
ALTER TABLE submission_intents ADD CONSTRAINT submission_intents_id_approval_case UNIQUE (id, approval_id, case_id);

-- --- approval invalidations: one per rejected intent, never changed ---------------------------------------------------

-- The approval row is never changed or deleted; this record says it is no longer actionable and why. `reopen` is what
-- the rejection's own transaction could do: reopened, or blocked by the conflicts it found on the PO identity
-- (the case then stays submission_rejected until RC1-750 resolves them).
CREATE TABLE approval_invalidations (
    approval_id          uuid PRIMARY KEY,
    intent_id            uuid NOT NULL UNIQUE,
    case_id              uuid NOT NULL,
    rejected_attempt_id  bigint NOT NULL UNIQUE REFERENCES submission_attempt_outcomes (attempt_id),
    reasons              jsonb NOT NULL CHECK (jsonb_typeof(reasons) = 'array'),   -- contract codes only
    reopen               text NOT NULL CHECK (reopen IN ('reopened', 'blocked_by_conflict')),
    blocking_conflicts   jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(blocking_conflicts) = 'array'),
    invalidated_by       text NOT NULL,
    invalidated_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (intent_id, approval_id, case_id) REFERENCES submission_intents (id, approval_id, case_id),
    UNIQUE (intent_id, approval_id, case_id, rejected_attempt_id),
    CHECK ((reopen = 'blocked_by_conflict') = (jsonb_array_length(blocking_conflicts) > 0))
);
CREATE TRIGGER approval_invalidations_immutable BEFORE UPDATE OR DELETE ON approval_invalidations
    FOR EACH ROW EXECUTE FUNCTION refuse_change();

-- Bound to its intent: the intent is rejected_no_create, and the rejected attempt is the one its proof names.
CREATE FUNCTION approval_invalidations_bind() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM submission_intents WHERE id = NEW.intent_id AND approval_id = NEW.approval_id
                   AND case_id = NEW.case_id AND status = 'rejected_no_create'
                   AND rejected_attempt_id = NEW.rejected_attempt_id) THEN
        RAISE EXCEPTION 'invalidation of approval % does not match a rejected_no_create intent and its proof',
            NEW.approval_id USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER approval_invalidations_bind BEFORE INSERT ON approval_invalidations
    FOR EACH ROW EXECUTE FUNCTION approval_invalidations_bind();

-- A rejection cannot commit without its invalidation: the same transaction must write both.
CREATE FUNCTION submission_rejection_invalidates() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM approval_invalidations WHERE intent_id = NEW.id) THEN
        RAISE EXCEPTION 'intent % is rejected_no_create without an approval invalidation', NEW.id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER submission_rejection_invalidates AFTER UPDATE OF status ON submission_intents
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.status = 'rejected_no_create')
    EXECUTE FUNCTION submission_rejection_invalidates();

-- --- reopenings: at most one per rejection --------------------------------------------------------------------------

CREATE TABLE case_reopenings (
    id                   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    case_id              uuid NOT NULL REFERENCES cases (id),
    intent_id            uuid NOT NULL UNIQUE,      -- one rejection, one reopening cycle
    approval_id          uuid NOT NULL,
    rejected_attempt_id  bigint NOT NULL,
    from_revision_id     bigint NOT NULL,           -- the approved revision: the carry-forward's parent
    reopened_by          text NOT NULL,
    created_at           timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (intent_id, approval_id, case_id, rejected_attempt_id)
        REFERENCES approval_invalidations (intent_id, approval_id, case_id, rejected_attempt_id),
    FOREIGN KEY (approval_id, from_revision_id) REFERENCES approvals (id, revision_id),
    UNIQUE (id, case_id, from_revision_id)
);
CREATE TRIGGER case_reopenings_immutable BEFORE UPDATE OR DELETE ON case_reopenings
    FOR EACH ROW EXECUTE FUNCTION refuse_change();

-- A reopening names the case's latest intent, while the case is submission_rejected, and only with no conflict open on
-- the PO identity (checked under the identity lock).
CREATE FUNCTION case_reopenings_check() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    i record;
BEGIN
    SELECT * INTO i FROM submission_intents WHERE case_id = NEW.case_id ORDER BY created_at DESC LIMIT 1;
    IF i.id IS DISTINCT FROM NEW.intent_id THEN
        RAISE EXCEPTION 'reopening of case % must name its latest intent', NEW.case_id
            USING ERRCODE = 'check_violation';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM cases WHERE id = NEW.case_id AND status = 'submission_rejected') THEN
        RAISE EXCEPTION 'case % is not submission_rejected', NEW.case_id USING ERRCODE = 'check_violation';
    END IF;
    PERFORM identity_xact_lock(i.scope, i.customer_id, i.po_normalized);
    IF EXISTS (SELECT 1 FROM submission_conflicts WHERE scope = i.scope AND customer_id = i.customer_id
               AND po_normalized = i.po_normalized) THEN
        RAISE EXCEPTION 'case % cannot reopen: a submission conflict is open on its PO', NEW.case_id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'case_reopenings_no_conflict';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER case_reopenings_check BEFORE INSERT ON case_reopenings
    FOR EACH ROW EXECUTE FUNCTION case_reopenings_check();

-- --- conflicts are written under the identity lock ------------------------------------------------------------------

CREATE FUNCTION submission_conflicts_lock() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM identity_xact_lock(NEW.scope, NEW.customer_id, NEW.po_normalized);
    RETURN NEW;
END $$;
CREATE TRIGGER submission_conflicts_lock BEFORE INSERT ON submission_conflicts
    FOR EACH ROW EXECUTE FUNCTION submission_conflicts_lock();

-- --- carry-forward revisions ----------------------------------------------------------------------------------------

ALTER TABLE revisions DROP CONSTRAINT revisions_kind_check;
ALTER TABLE revisions ADD CONSTRAINT revisions_kind_check
    CHECK (kind IN ('resolved_draft', 'selection', 'correction', 'carry_forward'));
ALTER TABLE revisions ADD COLUMN reopening_id bigint UNIQUE;   -- one carry-forward per reopening
ALTER TABLE revisions ADD COLUMN basis jsonb;                  -- the rejection it carries forward from
ALTER TABLE revisions ADD CONSTRAINT revisions_carry_forward_shape CHECK (
    (kind = 'carry_forward') = (reopening_id IS NOT NULL) AND (kind = 'carry_forward') = (basis IS NOT NULL)
    AND (kind <> 'carry_forward' OR (length(btrim(coalesce(reason, ''))) BETWEEN 3 AND 500
                                     AND (created_by ~ '^okta:.+$' OR created_by = 'dev:local'))));
ALTER TABLE revisions ADD CONSTRAINT revisions_reopening_parent FOREIGN KEY (reopening_id, case_id, parent_id)
    REFERENCES case_reopenings (id, case_id, from_revision_id);

-- After a reopening, the next revision is its carry-forward, and nothing else: it cites the latest reopening, its
-- parent is that reopening's approved revision and the current head, its business content equals the parent's, and its
-- basis is the invalidation's (intent, approval, rejected attempt, reasons). A new revision id, reviewer and reason make
-- it independently auditable even when the payload hash is the parent's.
CREATE FUNCTION revisions_after_reopening() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    r record;
    inv record;
    parent record;
    carried boolean;
BEGIN
    SELECT * INTO r FROM case_reopenings WHERE case_id = NEW.case_id ORDER BY id DESC LIMIT 1;
    carried := r.id IS NOT NULL AND EXISTS (SELECT 1 FROM revisions WHERE reopening_id = r.id);
    IF NEW.kind <> 'carry_forward' THEN
        IF r.id IS NOT NULL AND NOT carried THEN
            RAISE EXCEPTION 'case % was reopened: its next revision is the carry-forward', NEW.case_id
                USING ERRCODE = 'check_violation', CONSTRAINT = 'revisions_carry_forward_first';
        END IF;
        RETURN NEW;
    END IF;
    IF r.id IS NULL OR NEW.reopening_id IS DISTINCT FROM r.id OR carried THEN
        RAISE EXCEPTION 'a carry-forward of case % cites its latest reopening, once', NEW.case_id
            USING ERRCODE = 'check_violation';
    END IF;
    SELECT * INTO parent FROM revisions WHERE id = NEW.parent_id;
    IF NEW.parent_id IS DISTINCT FROM r.from_revision_id OR parent.number IS DISTINCT FROM NEW.number - 1
       OR EXISTS (SELECT 1 FROM revisions WHERE case_id = NEW.case_id AND number > parent.number) THEN
        RAISE EXCEPTION 'a carry-forward of case % follows the approved revision directly', NEW.case_id
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.payload IS DISTINCT FROM parent.payload OR NEW.payload_sha256 IS DISTINCT FROM parent.payload_sha256 THEN
        RAISE EXCEPTION 'a carry-forward keeps its parent''s business content' USING ERRCODE = 'check_violation';
    END IF;
    SELECT * INTO inv FROM approval_invalidations WHERE intent_id = r.intent_id;
    IF NEW.basis IS DISTINCT FROM jsonb_build_object(
            'reopening_id', r.id, 'intent_id', r.intent_id, 'approval_id', r.approval_id,
            'rejected_attempt_id', r.rejected_attempt_id, 'reasons', inv.reasons) THEN
        RAISE EXCEPTION 'a carry-forward''s basis is its reopening''s rejection' USING ERRCODE = 'check_violation';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM cases WHERE id = NEW.case_id AND status = 'draft_ready') THEN
        RAISE EXCEPTION 'case % is not open for review', NEW.case_id USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER revisions_after_reopening BEFORE INSERT ON revisions
    FOR EACH ROW EXECUTE FUNCTION revisions_after_reopening();

-- --- approvals after a reopening ------------------------------------------------------------------------------------

-- UNIQUE (revision_id) stays (ADR 0019, ADR 0022 decision 5). After a reopening, an approval names the carry-forward or
-- a later revision.
CREATE FUNCTION approvals_after_reopening() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    r record;
    cf integer;
BEGIN
    SELECT * INTO r FROM case_reopenings WHERE case_id = NEW.case_id ORDER BY id DESC LIMIT 1;
    IF r.id IS NULL THEN
        RETURN NEW;
    END IF;
    SELECT number INTO cf FROM revisions WHERE reopening_id = r.id;
    IF cf IS NULL OR NEW.revision_number < cf THEN
        RAISE EXCEPTION 'case % was reopened: approve its carry-forward or a later revision', NEW.case_id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'approvals_after_carry_forward';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER approvals_after_reopening BEFORE INSERT ON approvals
    FOR EACH ROW EXECUTE FUNCTION approvals_after_reopening();

-- --- a new intent: its own key, the logical order's reference, every earlier intent closed, no conflict ---------------

CREATE FUNCTION submission_intents_replacement() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    first_ref text;
BEGIN
    IF NEW.idempotency_key IS DISTINCT FROM 'harbor-intent-' || NEW.id::text THEN
        RAISE EXCEPTION 'intent % must use its own key', NEW.id USING ERRCODE = 'check_violation';
    END IF;
    PERFORM identity_xact_lock(NEW.scope, NEW.customer_id, NEW.po_normalized);
    IF EXISTS (SELECT 1 FROM submission_conflicts WHERE scope = NEW.scope AND customer_id = NEW.customer_id
               AND po_normalized = NEW.po_normalized) THEN
        RAISE EXCEPTION 'a submission conflict is open on this PO' USING ERRCODE = 'check_violation',
            CONSTRAINT = 'submission_intents_no_conflict';
    END IF;
    IF EXISTS (SELECT 1 FROM submission_intents i WHERE i.scope = NEW.scope AND i.customer_id = NEW.customer_id
               AND i.po_normalized = NEW.po_normalized
               AND NOT (i.status = 'rejected_no_create'
                        AND EXISTS (SELECT 1 FROM approval_invalidations v WHERE v.intent_id = i.id))) THEN
        RAISE EXCEPTION 'an earlier intent for this PO is not closed by a verified no-create rejection'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'submission_intents_prior_closed';
    END IF;
    SELECT external_ref INTO first_ref FROM submission_intents WHERE scope = NEW.scope
        AND customer_id = NEW.customer_id AND po_normalized = NEW.po_normalized ORDER BY created_at LIMIT 1;
    IF first_ref IS NOT NULL AND first_ref IS DISTINCT FROM NEW.external_ref THEN
        RAISE EXCEPTION 'a replacement intent keeps the logical order''s external reference'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'submission_intents_same_ref';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER submission_intents_replacement BEFORE INSERT ON submission_intents
    FOR EACH ROW EXECUTE FUNCTION submission_intents_replacement();

-- --- no dispatch for a decided intent, or while a conflict is open on its PO --------------------------------------------

CREATE OR REPLACE FUNCTION submission_attempts_match_intent() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    i record;
BEGIN
    SELECT * INTO i FROM submission_intents WHERE id = NEW.intent_id;
    IF i.id IS NULL OR i.idempotency_key IS DISTINCT FROM NEW.idempotency_key
       OR i.command_sha256 IS DISTINCT FROM NEW.command_sha256 THEN
        RAISE EXCEPTION 'attempt key or command hash differs from intent %', NEW.intent_id
            USING ERRCODE = 'check_violation';
    END IF;
    IF i.status IN ('confirmed', 'rejected_no_create') THEN
        RAISE EXCEPTION 'intent % is %: no dispatch is authorized under its key', i.id, i.status
            USING ERRCODE = 'check_violation', CONSTRAINT = 'submission_attempts_open_intent';
    END IF;
    PERFORM identity_xact_lock(i.scope, i.customer_id, i.po_normalized);
    IF EXISTS (SELECT 1 FROM submission_conflicts WHERE scope = i.scope AND customer_id = i.customer_id
               AND po_normalized = i.po_normalized) THEN
        RAISE EXCEPTION 'a submission conflict is open on this PO: no dispatch' USING ERRCODE = 'check_violation',
            CONSTRAINT = 'submission_attempts_no_conflict';
    END IF;
    RETURN NEW;
END $$;

-- --- the case edge back to review -----------------------------------------------------------------------------------

INSERT INTO case_transitions (from_status, to_status) VALUES ('submission_rejected', 'draft_ready');

-- 0011's trigger, plus: submission_rejected -> draft_ready needs the latest intent rejected_no_create, its reopening
-- record, and no conflict open on the PO identity (under the identity lock).
CREATE OR REPLACE FUNCTION cases_transition() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    raw text := current_setting('harbor.transition', true);
    ctx jsonb;
    latest text;
    li record;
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
    INSERT INTO case_events (case_id, from_status, to_status, actor, reason, ref)
    VALUES (OLD.id, OLD.status, NEW.status, ctx ->> 'actor', ctx ->> 'reason', COALESCE(ctx -> 'ref', '{}'));
    PERFORM set_config('harbor.transition', '', true);
    RETURN NEW;
END $$;

-- --- recording a rejection: invalidate, and reopen when nothing blocks it ---------------------------------------------

-- Called by the worker (harbor.submit_worker) in the rejection's transaction, after the intent is rejected_no_create
-- and the case is submission_rejected, and by the 0012 backfill. Idempotent: an existing invalidation or reopening is
-- returned, never written twice. Writes no case status: the caller moves the case (harbor.states.transition).
-- Lock order: the case row, then the identity key (the caller already holds the job and intent rows).
CREATE FUNCTION submission_record_rejection(p_intent uuid, p_actor text, p_reasons jsonb) RETURNS jsonb
LANGUAGE plpgsql AS $$
DECLARE
    i record;
    a record;
    inv record;
    case_status text;
    conflicts jsonb;
    reopening bigint;
BEGIN
    SELECT * INTO i FROM submission_intents WHERE id = p_intent;
    IF i.status IS DISTINCT FROM 'rejected_no_create' THEN
        RAISE EXCEPTION 'intent % is not rejected_no_create', p_intent USING ERRCODE = 'check_violation';
    END IF;
    SELECT status INTO case_status FROM cases WHERE id = i.case_id FOR NO KEY UPDATE;
    PERFORM identity_xact_lock(i.scope, i.customer_id, i.po_normalized);
    SELECT coalesce(jsonb_agg(id ORDER BY id), '[]') INTO conflicts FROM submission_conflicts
        WHERE scope = i.scope AND customer_id = i.customer_id AND po_normalized = i.po_normalized;
    SELECT * INTO inv FROM approval_invalidations WHERE intent_id = i.id;
    IF inv.approval_id IS NULL THEN
        INSERT INTO approval_invalidations (approval_id, intent_id, case_id, rejected_attempt_id, reasons, reopen,
                                            blocking_conflicts, invalidated_by)
        VALUES (i.approval_id, i.id, i.case_id, i.rejected_attempt_id, coalesce(p_reasons, '[]'),
                CASE WHEN conflicts = '[]' THEN 'reopened' ELSE 'blocked_by_conflict' END, conflicts, p_actor)
        RETURNING * INTO inv;
    END IF;
    SELECT id INTO reopening FROM case_reopenings WHERE intent_id = i.id;
    IF reopening IS NULL AND conflicts = '[]' AND case_status = 'submission_rejected'
       AND i.id = (SELECT id FROM submission_intents WHERE case_id = i.case_id ORDER BY created_at DESC LIMIT 1) THEN
        SELECT revision_id INTO a FROM approvals WHERE id = i.approval_id;
        INSERT INTO case_reopenings (case_id, intent_id, approval_id, rejected_attempt_id, from_revision_id,
                                     reopened_by)
        VALUES (i.case_id, i.id, i.approval_id, i.rejected_attempt_id, a.revision_id, p_actor)
        RETURNING id INTO reopening;
    END IF;
    RETURN jsonb_build_object('approval_id', i.approval_id, 'intent_id', i.id, 'case_id', i.case_id,
                              'rejected_attempt_id', i.rejected_attempt_id, 'reasons', inv.reasons,
                              'invalidated', inv.reopen, 'conflicts', conflicts, 'reopening_id', reopening);
END $$;

-- --- backfill: rejections recorded before 0012 ------------------------------------------------------------------------

-- Every rejected_no_create intent gets its invalidation (reasons from the case event that recorded the rejection, which
-- holds contract codes only). A case still submission_rejected whose latest intent it is, with no conflict, reopens
-- (actor `migration:0012`). Running it again changes nothing. A function so tests can run it on 0011-shaped rows.
CREATE FUNCTION submission_backfill_rejections(p_actor text) RETURNS integer LANGUAGE plpgsql AS $$
DECLARE
    r record;
    out jsonb;
    n integer := 0;
BEGIN
    FOR r IN
        SELECT i.id, i.case_id, i.rejected_attempt_id FROM submission_intents i
        WHERE i.status = 'rejected_no_create'
          AND (NOT EXISTS (SELECT 1 FROM approval_invalidations v WHERE v.intent_id = i.id)
               OR EXISTS (SELECT 1 FROM cases c WHERE c.id = i.case_id AND c.status = 'submission_rejected'))
        ORDER BY i.created_at
    LOOP
        out := submission_record_rejection(r.id, p_actor, (
            SELECT e.ref -> 'reasons' FROM case_events e WHERE e.case_id = r.case_id
              AND e.to_status = 'submission_rejected' AND e.ref ->> 'rejected_by' = 'outcome:' || r.rejected_attempt_id
            ORDER BY e.id DESC LIMIT 1));
        IF out ->> 'reopening_id' IS NOT NULL
           AND EXISTS (SELECT 1 FROM cases WHERE id = r.case_id AND status = 'submission_rejected')
           AND r.id = (SELECT id FROM submission_intents WHERE case_id = r.case_id ORDER BY created_at DESC LIMIT 1)
        THEN
            PERFORM set_config('harbor.transition', json_build_object(
                'case_id', r.case_id::text, 'from', 'submission_rejected', 'to', 'draft_ready',
                'actor', p_actor, 'reason', 'reopened for review after a verified no-create rejection',
                'ref', json_build_object('intent_id', r.id, 'approval_id', out ->> 'approval_id',
                                         'reopening_id', (out ->> 'reopening_id')::bigint,
                                         'rejected_by', 'outcome:' || r.rejected_attempt_id))::text, true);
            UPDATE cases SET status = 'draft_ready' WHERE id = r.case_id;
            n := n + 1;
        END IF;
    END LOOP;
    RETURN n;
END $$;

SELECT submission_backfill_rejections('migration:0012');
