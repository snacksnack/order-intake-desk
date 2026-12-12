-- RC1-784: restoring Harbor's database from a backup (ADR 0035; PRD NF-01, NF-09, AT-34).
--
-- 1. harbor_restores: one row per restore, written by `python -m harbor.restore record` before any Harbor process
--    starts on the restored database. It names the lost window (backup taken at -> restored at), what was found
--    (migration level, dataset head, the sandbox's observed dataset) and the counter gap applied. `id_floors` holds
--    each sequence's value right after the gap: an id above its floor was issued after the restore.
-- 2. harbor_restore_suspects: every intent that was non-terminal in the restored database. A suspect may have been
--    sent and created in the window. Its restored status is what Harbor knew at the backup, never proof.
-- 3. A suspect with no answered lookup since its restore counts as uncertain (harbor.submit_worker), so it is looked
--    up before any POST. Two intent edges let a pending suspect be decided by that lookup, and only by it:
--    pending -> confirmed (a verified FOUND lookup authorized after the restore) and pending -> outcome_unknown (a
--    lookup after the restore found an order that does not verify). The case edge approved -> submitted is guarded by
--    the existing case trigger, which requires a confirmed latest intent.
--
-- Nothing here changes fencing, budgets, the pause check, the dataset fence or the conflict rules.

CREATE TABLE harbor_restores (
    id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    backup_label      text NOT NULL UNIQUE CHECK (length(backup_label) BETWEEN 3 AND 200),
    backup_taken_at   timestamptz NOT NULL,
    restored_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
    method            text NOT NULL CHECK (method IN ('pg_restore', 'neon_branch_restore', 'neon_branch_at_time')),
    actor             text NOT NULL,
    reason            text NOT NULL CHECK (length(reason) BETWEEN 3 AND 500),
    fingerprint       char(64) NOT NULL,
    migration_level   text NOT NULL,
    head_epoch        integer,
    head_dataset      text,
    observed_dataset  text,
    observed_sandbox  text,
    token_gap         bigint NOT NULL CHECK (token_gap > 0),
    id_gap            bigint NOT NULL CHECK (id_gap > 0),
    id_floors         jsonb NOT NULL CHECK (jsonb_typeof(id_floors) = 'object'),
    sessions_ended    integer NOT NULL CHECK (sessions_ended >= 0),
    CHECK (backup_taken_at < restored_at)
);

CREATE TABLE harbor_restore_suspects (
    restore_id         bigint NOT NULL REFERENCES harbor_restores (id),
    intent_id          uuid NOT NULL REFERENCES submission_intents (id),
    case_id            uuid NOT NULL REFERENCES cases (id),
    job_id             bigint REFERENCES jobs (id),
    scope              text NOT NULL,
    intent_status      text NOT NULL CHECK (intent_status IN ('pending', 'dispatching', 'outcome_unknown')),
    case_status        text NOT NULL,
    PRIMARY KEY (restore_id, intent_id)
);
CREATE INDEX harbor_restore_suspects_by_intent ON harbor_restore_suspects (intent_id);
CREATE INDEX harbor_restore_suspects_by_case ON harbor_restore_suspects (case_id);

DO $$
DECLARE
    t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['harbor_restores', 'harbor_restore_suspects']
    LOOP
        EXECUTE format('CREATE TRIGGER %I BEFORE UPDATE OR DELETE ON %I FOR EACH ROW EXECUTE FUNCTION refuse_change()',
                       t || '_immutable', t);
        EXECUTE format('CREATE TRIGGER %I BEFORE TRUNCATE ON %I FOR EACH STATEMENT EXECUTE FUNCTION refuse_truncate()',
                       t || '_no_truncate', t);
    END LOOP;
END $$;

-- A lookup of this intent authorized after a restore that lists it as a suspect, with an answer recorded.
CREATE FUNCTION restore_lookup_after(p_intent uuid, p_lookup bigint, p_found_only boolean) RETURNS boolean
LANGUAGE sql STABLE AS $$
    SELECT EXISTS (
        SELECT 1 FROM harbor_restore_suspects s
        JOIN harbor_restores r ON r.id = s.restore_id
        JOIN submission_lookups l ON l.intent_id = s.intent_id
            AND l.id > (r.id_floors ->> 'submission_lookups_id_seq')::bigint
        JOIN submission_lookup_outcomes o ON o.lookup_id = l.id
        WHERE s.intent_id = p_intent AND (p_lookup IS NULL OR l.id = p_lookup)
          AND (NOT p_found_only OR o.classification = 'FOUND'))
$$;

-- 0011's guard, plus the two edges a restore suspect's lookup may take.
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
            ('outcome_unknown', 'rejected_no_create'),
            ('pending', 'confirmed'), ('pending', 'outcome_unknown')) THEN
        RAISE EXCEPTION 'submission intent % -> % is not allowed', OLD.status, NEW.status
            USING ERRCODE = 'check_violation';
    END IF;
    -- RC1-784: a pending intent leaves pending without an attempt only on the evidence of a lookup made after a restore
    -- that lists it as a suspect. Confirmation needs that lookup itself; a hold needs a FOUND answer from one.
    IF OLD.status = 'pending' AND NEW.status = 'confirmed'
       AND (NEW.confirmed_lookup_id IS NULL OR NOT restore_lookup_after(NEW.id, NEW.confirmed_lookup_id, true)) THEN
        RAISE EXCEPTION 'pending intent % is confirmed only by a lookup made after a restore', NEW.id
            USING ERRCODE = 'check_violation';
    END IF;
    IF OLD.status = 'pending' AND NEW.status = 'outcome_unknown' AND NOT restore_lookup_after(NEW.id, NULL, true) THEN
        RAISE EXCEPTION 'pending intent % becomes outcome_unknown only on a lookup made after a restore', NEW.id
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

-- The case follows a pending suspect confirmed by its lookup. The 0011 case trigger already requires the case's latest
-- intent to be confirmed for any move to submitted.
INSERT INTO case_transitions (from_status, to_status) VALUES ('approved', 'submitted');
