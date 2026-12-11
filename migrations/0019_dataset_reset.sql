-- RC1-774: reset the demo dataset with job fencing (ADR 0031; PRD IN-08, SU-09, NF-08, AP-06, AT-32).
--
-- 1. dataset_events: the only record of which sandbox dataset is current. One chain for the whole database (one
--    owner scope, one sandbox), append-only and linear. A root `bind` opens epoch 1; a root `reset` opens epoch 2;
--    every later event is a `reset` opening its predecessor's epoch + 1.
-- 2. dataset_requests, dataset_seed_calls, dataset_seed_answers: who asked for what, and every call to the sandbox's
--    compare-and-set reset and its answer, recorded before the call and after it. dataset_seedings: the gate that
--    opens an epoch for approval, published only under the dataset lock for the head with a positive answer and no
--    negative one.
-- 3. dataset_epoch on cases (stamped at intake), jobs, intents, identities, conflicts, verification episodes and
--    resolutions. It is set once and never changes: nothing is ever moved to another epoch.
-- 4. Fencing: an intent is created only in the current, open epoch, naming its bound dataset; a dispatch is authorized
--    only for an intent of the current epoch. dataset_fence_holds records each claim a retirement stopped.
-- 5. Epoch isolation: every identity key, cross-case relationship and conflict reader is scoped to one epoch.
--
-- The dataset lock (advisory 7740001, 0): shared by intake, approval, dispatch authorization, and the triggers that
-- guard them; exclusive only by bind and reset, which try-lock it and take no other domain lock while they hold it.
-- This is an application-enforced audit record, not a complete audit log (RC1-778, RC1-779 outstanding).

-- --- the lock and the head --------------------------------------------------------------------------------------------

CREATE FUNCTION dataset_lock_shared() RETURNS void LANGUAGE sql AS $$
    SELECT pg_advisory_xact_lock_shared(7740001, 0)
$$;

-- --- requests ---------------------------------------------------------------------------------------------------------

-- One row per request that did something: a bind, a reset, or a completion that authorized a call or published a gate.
-- A request id names one request by one actor, whatever its action. Refusals write nothing.
CREATE TABLE dataset_requests (
    id                 bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    actor              text NOT NULL CHECK (actor ~ '^okta:.+$' OR actor = 'dev:local'),
    client_request_id  text NOT NULL CHECK (length(client_request_id) BETWEEN 8 AND 200),
    action             text NOT NULL CHECK (action IN ('bind', 'reset', 'complete')),
    fingerprint        char(64) NOT NULL,
    scope              text NOT NULL,
    reason             text NOT NULL CHECK (reason = btrim(reason) AND length(reason) BETWEEN 3 AND 500),
    request_id         text,
    -- A completion names the reset it asked to complete, so its replay finds it whoever made the call or published
    -- the gate (foreign key added below, once the chain exists).
    target_event       bigint,
    created_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (actor, client_request_id),
    CONSTRAINT dataset_requests_target CHECK ((action = 'complete') = (target_event IS NOT NULL))
);

-- --- the chain --------------------------------------------------------------------------------------------------------

CREATE TABLE dataset_events (
    id                 bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    seq                integer NOT NULL UNIQUE CHECK (seq >= 1),        -- one root, each position taken once
    kind               text NOT NULL CHECK (kind IN ('bind', 'reset')),
    epoch              integer NOT NULL CHECK (epoch >= 1),
    follows            bigint,
    follows_seq        integer,
    follows_epoch      integer,
    supersedes         bigint,                                         -- = follows: the pending reset given up
    scope              text NOT NULL CHECK (length(scope) BETWEEN 1 AND 200),
    sandbox_id         text NOT NULL CHECK (length(sandbox_id) BETWEEN 1 AND 200),
    dataset            text NOT NULL UNIQUE CHECK (length(dataset) BETWEEN 8 AND 100),
    expect_current     text,                                           -- a reset's stored compare-and-set value
    observed_current   text,                                           -- what the sandbox said was current
    divergence         jsonb,                                          -- {bound, observed} when acknowledged
    legacy_intents     integer,                                        -- bind: open epoch-1 intents it checked
    request            bigint NOT NULL UNIQUE REFERENCES dataset_requests (id),
    created_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (id, epoch, seq),
    FOREIGN KEY (follows, follows_epoch, follows_seq) REFERENCES dataset_events (id, epoch, seq),
    CHECK ((seq = 1) = (follows IS NULL)),
    CHECK ((follows IS NULL) = (follows_seq IS NULL) AND (follows IS NULL) = (follows_epoch IS NULL)),
    CHECK (follows_seq IS NULL OR follows_seq = seq - 1),
    -- epochs: root bind 1, root reset 2, then predecessor + 1; a bind is only ever the root
    CHECK ((kind = 'bind' AND seq = 1 AND epoch = 1)
           OR (kind = 'reset' AND seq = 1 AND epoch = 2)
           OR (kind = 'reset' AND seq > 1 AND epoch = follows_epoch + 1)),
    CHECK ((kind = 'reset') = (expect_current IS NOT NULL)),
    CHECK (kind = 'reset' OR (observed_current = dataset AND supersedes IS NULL AND divergence IS NULL)),
    CHECK ((kind = 'bind') = (legacy_intents IS NOT NULL)),
    CHECK (supersedes IS NULL OR supersedes = follows),
    CHECK (divergence IS NULL OR (divergence ? 'bound' AND divergence ? 'observed'))
);

ALTER TABLE dataset_requests ADD CONSTRAINT dataset_requests_target_event
    FOREIGN KEY (target_event) REFERENCES dataset_events (id);

CREATE TABLE dataset_seed_calls (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    event_id        bigint NOT NULL REFERENCES dataset_events (id),
    call_no         integer NOT NULL CHECK (call_no BETWEEN 1 AND 8),
    request         bigint NOT NULL UNIQUE REFERENCES dataset_requests (id),   -- each request authorizes one call
    dataset         text NOT NULL,
    expect_current  text NOT NULL,
    owner           text NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (event_id, call_no),
    UNIQUE (id, event_id)
);

CREATE TABLE dataset_seed_answers (
    call_id          bigint PRIMARY KEY REFERENCES dataset_seed_calls (id),     -- at most one answer per call
    event_id         bigint NOT NULL,
    classification   text NOT NULL CHECK (classification IN
                         ('SEEDED', 'ALREADY_CURRENT', 'STALE', 'RETIRED_FOREVER', 'UNKNOWN')),
    http_status      integer,
    sandbox_id       text,
    current_dataset  text,
    response         jsonb,
    detail           text,
    created_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (call_id, event_id) REFERENCES dataset_seed_calls (id, event_id)
);

-- The gate: an epoch is open for approval once its event has one of these. Bind: from its own observation.
CREATE TABLE dataset_seedings (
    event_id      bigint PRIMARY KEY REFERENCES dataset_events (id),
    epoch         integer NOT NULL UNIQUE,
    dataset       text NOT NULL,
    sandbox_id    text NOT NULL,
    answer_call   bigint REFERENCES dataset_seed_answers (call_id),
    published_by  bigint NOT NULL UNIQUE REFERENCES dataset_requests (id),
    created_at    timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE FUNCTION dataset_head() RETURNS dataset_events LANGUAGE sql STABLE AS $$
    SELECT * FROM dataset_events ORDER BY seq DESC LIMIT 1
$$;

-- The current epoch: the head's, or 1 before any event.
CREATE FUNCTION dataset_current_epoch() RETURNS integer LANGUAGE sql STABLE AS $$
    SELECT coalesce((SELECT epoch FROM dataset_events ORDER BY seq DESC LIMIT 1), 1)
$$;

-- An event's negative answers: proof that its dataset was not current and can never be (ADR 0031 section 4.3).
CREATE FUNCTION dataset_event_refuted(p_event bigint) RETURNS boolean LANGUAGE sql STABLE AS $$
    SELECT EXISTS (SELECT 1 FROM dataset_seed_answers WHERE event_id = p_event
                   AND classification IN ('STALE', 'RETIRED_FOREVER'))
$$;

CREATE FUNCTION dataset_events_chain() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    root record;
    prev record;
BEGIN
    IF NEW.seq > 1 THEN
        SELECT * INTO root FROM dataset_events WHERE seq = 1;
        IF (root.scope, root.sandbox_id) IS DISTINCT FROM (NEW.scope, NEW.sandbox_id) THEN
            RAISE EXCEPTION 'dataset events have one owner scope and one sandbox'
                USING ERRCODE = 'check_violation', CONSTRAINT = 'dataset_events_one_owner';
        END IF;
        SELECT * INTO prev FROM dataset_events WHERE id = NEW.follows;
        IF NEW.supersedes IS NULL AND NOT EXISTS (SELECT 1 FROM dataset_seedings WHERE event_id = prev.id) THEN
            RAISE EXCEPTION 'a reset is pending: another reset may only supersede it'
                USING ERRCODE = 'check_violation', CONSTRAINT = 'dataset_events_one_pending';
        END IF;
        IF NEW.supersedes IS NOT NULL AND (EXISTS (SELECT 1 FROM dataset_seedings WHERE event_id = prev.id)
                                          OR NOT dataset_event_refuted(prev.id)) THEN
            RAISE EXCEPTION 'only a pending reset with a negative sandbox answer may be superseded'
                USING ERRCODE = 'check_violation', CONSTRAINT = 'dataset_events_supersede_refuted';
        END IF;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM dataset_requests WHERE id = NEW.request AND action = NEW.kind
                   AND scope = NEW.scope) THEN
        RAISE EXCEPTION 'a dataset event names its own % request', NEW.kind USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER dataset_events_chain BEFORE INSERT ON dataset_events
    FOR EACH ROW EXECUTE FUNCTION dataset_events_chain();

-- A call sends its event's stored values, only while the event is the head and not yet open.
CREATE FUNCTION dataset_seed_calls_bind() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    e record;
BEGIN
    SELECT * INTO e FROM dataset_events WHERE id = NEW.event_id;
    IF e.kind IS DISTINCT FROM 'reset' OR NEW.dataset IS DISTINCT FROM e.dataset
       OR NEW.expect_current IS DISTINCT FROM e.expect_current THEN
        RAISE EXCEPTION 'a seed call sends its reset''s stored dataset and expectation'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'dataset_seed_calls_stored_values';
    END IF;
    IF e.id IS DISTINCT FROM (dataset_head()).id OR EXISTS (SELECT 1 FROM dataset_seedings WHERE event_id = e.id) THEN
        RAISE EXCEPTION 'reset % is not the pending head: no call' , e.id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'dataset_seed_calls_pending_head';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM dataset_requests r WHERE r.id = NEW.request
                   AND (r.id = e.request OR r.action = 'complete')) THEN
        RAISE EXCEPTION 'a seed call is authorized by its reset or by a completion request'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER dataset_seed_calls_bind BEFORE INSERT ON dataset_seed_calls
    FOR EACH ROW EXECUTE FUNCTION dataset_seed_calls_bind();

-- Publishing the gate (ADR 0031 section 4.3): under the shared dataset lock, for the head only, from a positive answer
-- naming the event's dataset and sandbox, and never once a negative answer is recorded.
CREATE FUNCTION dataset_seedings_gate() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    e record;
    a record;
BEGIN
    PERFORM dataset_lock_shared();
    SELECT * INTO e FROM dataset_events WHERE id = NEW.event_id;
    IF e.id IS DISTINCT FROM (dataset_head()).id THEN
        RAISE EXCEPTION 'event % is not the head: it never opens', NEW.event_id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'dataset_seedings_head';
    END IF;
    IF (NEW.epoch, NEW.dataset, NEW.sandbox_id) IS DISTINCT FROM (e.epoch, e.dataset, e.sandbox_id) THEN
        RAISE EXCEPTION 'a seeding names its event''s epoch, dataset and sandbox' USING ERRCODE = 'check_violation';
    END IF;
    IF e.kind = 'bind' THEN
        IF NEW.answer_call IS NOT NULL OR NEW.published_by IS DISTINCT FROM e.request THEN
            RAISE EXCEPTION 'a bind opens from its own observation' USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END IF;
    SELECT * INTO a FROM dataset_seed_answers WHERE call_id = NEW.answer_call AND event_id = e.id;
    IF a.classification IS NULL OR a.classification NOT IN ('SEEDED', 'ALREADY_CURRENT')
       OR a.current_dataset IS DISTINCT FROM e.dataset OR a.sandbox_id IS DISTINCT FROM e.sandbox_id THEN
        RAISE EXCEPTION 'reset % opens only from a positive answer naming its dataset and sandbox', e.id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'dataset_seedings_positive';
    END IF;
    IF dataset_event_refuted(e.id) THEN
        RAISE EXCEPTION 'reset % has a negative sandbox answer: it never opens', e.id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'dataset_seedings_not_refuted';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER dataset_seedings_gate BEFORE INSERT ON dataset_seedings
    FOR EACH ROW EXECUTE FUNCTION dataset_seedings_gate();

-- The epoch open for approval, and its dataset (NULL: none is open).
CREATE FUNCTION dataset_open() RETURNS TABLE (epoch integer, dataset text, scope text) LANGUAGE sql STABLE AS $$
    SELECT e.epoch, e.dataset, e.scope FROM dataset_events e JOIN dataset_seedings s ON s.event_id = e.id
    WHERE e.id = (dataset_head()).id
$$;

-- --- epochs on rows -------------------------------------------------------------------------------------------------

-- Every existing row belongs to epoch 1: the state it was created in. The column then has no default: cases are
-- stamped at intake, everything else takes its case's epoch.
ALTER TABLE cases ADD COLUMN dataset_epoch integer NOT NULL DEFAULT 1;
ALTER TABLE cases ALTER COLUMN dataset_epoch DROP DEFAULT;
DO $$
DECLARE
    t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['jobs', 'submission_intents', 'case_identities', 'artifact_identities',
                             'submission_conflicts', 'conflict_verify_episodes', 'submission_conflict_resolutions']
    LOOP
        EXECUTE format('ALTER TABLE %I ADD COLUMN dataset_epoch integer NOT NULL DEFAULT 1', t);
        EXECUTE format('ALTER TABLE %I ALTER COLUMN dataset_epoch DROP DEFAULT', t);
    END LOOP;
END $$;

-- A new case belongs to the current epoch, read under the shared dataset lock (intake takes it first and passes it).
CREATE FUNCTION cases_dataset_epoch() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    cur integer;
BEGIN
    PERFORM dataset_lock_shared();
    cur := dataset_current_epoch();
    IF NEW.dataset_epoch IS NULL THEN
        NEW.dataset_epoch := cur;
    ELSIF NEW.dataset_epoch <> cur THEN
        RAISE EXCEPTION 'case % must belong to the current epoch %, not %', NEW.id, cur, NEW.dataset_epoch
            USING ERRCODE = 'check_violation', CONSTRAINT = 'cases_current_epoch';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER cases_dataset_epoch BEFORE INSERT ON cases FOR EACH ROW EXECUTE FUNCTION cases_dataset_epoch();

-- Everything else takes its case's epoch.
CREATE FUNCTION dataset_epoch_of_case() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    e integer;
BEGIN
    SELECT dataset_epoch INTO e FROM cases WHERE id = NEW.case_id;
    IF NEW.dataset_epoch IS NULL THEN
        NEW.dataset_epoch := e;
    ELSIF NEW.dataset_epoch IS DISTINCT FROM e THEN
        RAISE EXCEPTION '%: row of case % must carry its case''s epoch %', TG_TABLE_NAME, NEW.case_id, e
            USING ERRCODE = 'check_violation', CONSTRAINT = TG_TABLE_NAME || '_case_epoch';
    END IF;
    RETURN NEW;
END $$;

-- Set once: nothing moves to another epoch.
CREATE FUNCTION dataset_epoch_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.dataset_epoch IS DISTINCT FROM OLD.dataset_epoch THEN
        RAISE EXCEPTION '%: a row''s dataset epoch never changes', TG_TABLE_NAME
            USING ERRCODE = 'check_violation', CONSTRAINT = TG_TABLE_NAME || '_epoch_immutable';
    END IF;
    RETURN NEW;
END $$;

DO $$
DECLARE
    t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['jobs', 'submission_intents', 'case_identities', 'artifact_identities',
                             'submission_conflicts', 'conflict_verify_episodes', 'submission_conflict_resolutions']
    LOOP
        -- "a_" sorts first: the epoch is set before any other BEFORE INSERT trigger reads it
        EXECUTE format('CREATE TRIGGER %I BEFORE INSERT ON %I FOR EACH ROW EXECUTE FUNCTION dataset_epoch_of_case()',
                       'a_' || t || '_epoch', t);
    END LOOP;
    FOREACH t IN ARRAY ARRAY['cases', 'jobs', 'submission_intents', 'case_identities', 'artifact_identities']
    LOOP
        EXECUTE format('CREATE TRIGGER %I BEFORE UPDATE OF dataset_epoch ON %I FOR EACH ROW '
                       'EXECUTE FUNCTION dataset_epoch_immutable()', t || '_epoch_immutable', t);
    END LOOP;
END $$;

-- --- the approval gate and the dispatch fence --------------------------------------------------------------------------

-- An intent is created only in the owner scope's current epoch, once it is open, naming its bound dataset.
CREATE FUNCTION submission_intents_dataset_gate() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    h record;
    o record;
BEGIN
    PERFORM dataset_lock_shared();
    h := dataset_head();
    IF h.id IS NULL THEN
        RAISE EXCEPTION 'no dataset is bound: no intent' USING ERRCODE = 'check_violation',
            CONSTRAINT = 'submission_intents_dataset_unbound';
    END IF;
    IF NEW.scope IS DISTINCT FROM h.scope THEN
        RAISE EXCEPTION 'scope % does not own the dataset', NEW.scope USING ERRCODE = 'check_violation',
            CONSTRAINT = 'submission_intents_dataset_not_owned';
    END IF;
    IF NEW.dataset_epoch IS DISTINCT FROM h.epoch THEN
        RAISE EXCEPTION 'case % belongs to retired epoch %', NEW.case_id, NEW.dataset_epoch
            USING ERRCODE = 'check_violation', CONSTRAINT = 'submission_intents_dataset_retired';
    END IF;
    SELECT * INTO o FROM dataset_open();
    IF o.epoch IS NULL THEN
        RAISE EXCEPTION 'epoch % is not open for approval yet', h.epoch USING ERRCODE = 'check_violation',
            CONSTRAINT = 'submission_intents_dataset_seeding_pending';
    END IF;
    IF NEW.dataset IS DISTINCT FROM o.dataset THEN
        RAISE EXCEPTION 'intent names dataset %, epoch % is bound to %', NEW.dataset, o.epoch, o.dataset
            USING ERRCODE = 'check_violation', CONSTRAINT = 'submission_intents_dataset_mismatch';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER submission_intents_dataset_gate BEFORE INSERT ON submission_intents
    FOR EACH ROW EXECUTE FUNCTION submission_intents_dataset_gate();

-- No dispatch is authorized for an intent of a retired epoch (ADR 0031 section 7).
CREATE FUNCTION submission_attempts_dataset_fence() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    e integer;
BEGIN
    PERFORM dataset_lock_shared();
    SELECT dataset_epoch INTO e FROM submission_intents WHERE id = NEW.intent_id;
    IF e IS DISTINCT FROM dataset_current_epoch() THEN
        RAISE EXCEPTION 'intent % belongs to retired epoch %: no dispatch', NEW.intent_id, e
            USING ERRCODE = 'check_violation', CONSTRAINT = 'submission_attempts_dataset_retired';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER submission_attempts_dataset_fence BEFORE INSERT ON submission_attempts
    FOR EACH ROW EXECUTE FUNCTION submission_attempts_dataset_fence();

-- One row per claim a retirement stopped before it authorized a POST, written in the fencing transaction.
CREATE TABLE dataset_fence_holds (
    id                 bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    job_id             bigint NOT NULL REFERENCES jobs (id),
    fencing_token      bigint NOT NULL,
    window_started_at  timestamptz,
    intent_id          uuid NOT NULL REFERENCES submission_intents (id),
    case_id            uuid NOT NULL REFERENCES cases (id),
    scope              text NOT NULL,
    dataset_epoch      integer NOT NULL,
    event_id           bigint NOT NULL REFERENCES dataset_events (id),   -- the event that retired the epoch
    disposition        text NOT NULL CHECK (disposition IN ('held', 'lookup_scheduled', 'exhausted')),
    intent_status      text NOT NULL,
    not_before         timestamptz,
    created_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (job_id, fencing_token),
    CHECK ((disposition = 'lookup_scheduled') = (not_before IS NOT NULL))
);
CREATE INDEX dataset_fence_holds_by_case ON dataset_fence_holds (case_id, id);

CREATE FUNCTION dataset_fence_holds_match() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM jobs j JOIN submission_intents i ON i.id = j.intent_id
                   WHERE j.id = NEW.job_id AND j.kind = 'submit' AND j.intent_id = NEW.intent_id
                     AND j.case_id = NEW.case_id AND i.scope = NEW.scope AND i.dataset_epoch = NEW.dataset_epoch) THEN
        RAISE EXCEPTION 'a fence hold matches its job''s intent, case, scope and epoch'
            USING ERRCODE = 'check_violation';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM dataset_events WHERE id = NEW.event_id AND epoch = NEW.dataset_epoch + 1) THEN
        RAISE EXCEPTION 'a fence hold names the event that retired its epoch' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER dataset_fence_holds_match BEFORE INSERT ON dataset_fence_holds
    FOR EACH ROW EXECUTE FUNCTION dataset_fence_holds_match();

-- --- epoch isolation: keys ----------------------------------------------------------------------------------------------

ALTER TABLE artifact_identities DROP CONSTRAINT artifact_identities_pkey;
ALTER TABLE artifact_identities ADD PRIMARY KEY (scope, dataset_epoch, artifact_sha256);

DROP INDEX case_identities_one_logical;
CREATE UNIQUE INDEX case_identities_one_logical ON case_identities (scope, dataset_epoch, customer_id, po_normalized)
    WHERE role = 'logical';

DROP INDEX submission_intents_one_open_per_po;
CREATE UNIQUE INDEX submission_intents_one_open_per_po
    ON submission_intents (scope, dataset_epoch, customer_id, po_normalized) WHERE status <> 'rejected_no_create';
DROP INDEX submission_intents_by_identity;
CREATE INDEX submission_intents_by_identity
    ON submission_intents (scope, dataset_epoch, customer_id, po_normalized, created_at);
DROP INDEX submission_conflicts_by_identity;
CREATE INDEX submission_conflicts_by_identity
    ON submission_conflicts (scope, dataset_epoch, customer_id, po_normalized);

ALTER TABLE conflict_verify_episodes DROP CONSTRAINT conflict_verify_episodes_scope_customer_id_po_normalized_p_fkey;
ALTER TABLE conflict_verify_episodes DROP CONSTRAINT conflict_verify_episodes_scope_customer_id_po_normalized_id_key;
ALTER TABLE conflict_verify_episodes DROP CONSTRAINT conflict_verify_episodes_scope_customer_id_po_normalized_se_key;
ALTER TABLE conflict_verify_episodes ADD CONSTRAINT conflict_verify_episodes_one_position
    UNIQUE (scope, dataset_epoch, customer_id, po_normalized, seq);
ALTER TABLE conflict_verify_episodes ADD CONSTRAINT conflict_verify_episodes_link_key
    UNIQUE (scope, dataset_epoch, customer_id, po_normalized, id, seq);
ALTER TABLE conflict_verify_episodes ADD CONSTRAINT conflict_verify_episodes_previous
    FOREIGN KEY (scope, dataset_epoch, customer_id, po_normalized, previous_id, previous_seq)
    REFERENCES conflict_verify_episodes (scope, dataset_epoch, customer_id, po_normalized, id, seq);

-- --- epoch isolation: relationships -------------------------------------------------------------------------------------

-- Two cases related by a link, a decision or an inherited source belong to one epoch. Each trigger is named
-- a_same_epoch so it fires before the table's other BEFORE INSERT triggers (they fire in name order).
CREATE FUNCTION dataset_same_epoch(p_a uuid, p_b uuid) RETURNS boolean LANGUAGE sql STABLE AS $$
    SELECT (SELECT dataset_epoch FROM cases WHERE id = p_a) = (SELECT dataset_epoch FROM cases WHERE id = p_b)
$$;

CREATE FUNCTION case_links_same_epoch() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT dataset_same_epoch(NEW.case_id, NEW.logical_case_id) THEN
        RAISE EXCEPTION '%: cases % and % belong to different dataset epochs', TG_TABLE_NAME, NEW.case_id,
            NEW.logical_case_id USING ERRCODE = 'check_violation', CONSTRAINT = TG_TABLE_NAME || '_same_epoch';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER a_same_epoch BEFORE INSERT ON case_links
    FOR EACH ROW EXECUTE FUNCTION case_links_same_epoch();
CREATE TRIGGER a_same_epoch BEFORE INSERT ON case_link_decisions
    FOR EACH ROW EXECUTE FUNCTION case_links_same_epoch();
CREATE TRIGGER a_same_epoch BEFORE INSERT OR UPDATE OF logical_case_id ON case_identities
    FOR EACH ROW WHEN (NEW.logical_case_id IS NOT NULL) EXECUTE FUNCTION case_links_same_epoch();

CREATE FUNCTION case_inherited_sources_same_epoch() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT dataset_same_epoch(NEW.case_id, NEW.source_case_id) THEN
        RAISE EXCEPTION 'inherited source: cases % and % belong to different dataset epochs', NEW.case_id,
            NEW.source_case_id USING ERRCODE = 'check_violation', CONSTRAINT = 'case_inherited_sources_same_epoch';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER a_same_epoch BEFORE INSERT ON case_inherited_sources
    FOR EACH ROW EXECUTE FUNCTION case_inherited_sources_same_epoch();

-- --- epoch isolation: conflict readers ---------------------------------------------------------------------------------
-- Each function below is its latest definition (0012, 0014, 0018) with one change: a conflict, an earlier intent or
-- an episode counts only in the same dataset epoch. Everything else is unchanged.

DROP FUNCTION open_submission_conflicts(text, text, text);
CREATE FUNCTION open_submission_conflicts(p_scope text, p_epoch integer, p_customer_id text, p_po_normalized text)
RETURNS TABLE (id bigint) LANGUAGE sql STABLE AS $$
    SELECT c.id FROM submission_conflicts c
    WHERE c.scope = p_scope AND c.dataset_epoch = p_epoch AND c.customer_id = p_customer_id
      AND c.po_normalized = p_po_normalized
      AND NOT EXISTS (SELECT 1 FROM submission_conflict_resolution_items r WHERE r.conflict_id = c.id)
    ORDER BY c.id
$$;

CREATE OR REPLACE FUNCTION case_reopenings_check() RETURNS trigger LANGUAGE plpgsql AS $$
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
               AND po_normalized = i.po_normalized AND dataset_epoch = i.dataset_epoch) THEN
        RAISE EXCEPTION 'case % cannot reopen: a submission conflict is open on its PO', NEW.case_id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'case_reopenings_no_conflict';
    END IF;
    RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION submission_intents_replacement() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    first_ref text;
BEGIN
    IF NEW.idempotency_key IS DISTINCT FROM 'harbor-intent-' || NEW.id::text THEN
        RAISE EXCEPTION 'intent % must use its own key', NEW.id USING ERRCODE = 'check_violation';
    END IF;
    PERFORM identity_xact_lock(NEW.scope, NEW.customer_id, NEW.po_normalized);
    IF EXISTS (SELECT 1 FROM submission_conflicts WHERE scope = NEW.scope AND customer_id = NEW.customer_id
               AND po_normalized = NEW.po_normalized AND dataset_epoch = NEW.dataset_epoch) THEN
        RAISE EXCEPTION 'a submission conflict is open on this PO' USING ERRCODE = 'check_violation',
            CONSTRAINT = 'submission_intents_no_conflict';
    END IF;
    IF EXISTS (SELECT 1 FROM submission_intents i WHERE i.scope = NEW.scope AND i.customer_id = NEW.customer_id
               AND i.po_normalized = NEW.po_normalized AND i.dataset_epoch = NEW.dataset_epoch
               AND NOT (i.status = 'rejected_no_create'
                        AND EXISTS (SELECT 1 FROM approval_invalidations v WHERE v.intent_id = i.id))) THEN
        RAISE EXCEPTION 'an earlier intent for this PO is not closed by a verified no-create rejection'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'submission_intents_prior_closed';
    END IF;
    SELECT external_ref INTO first_ref FROM submission_intents WHERE scope = NEW.scope
        AND customer_id = NEW.customer_id AND po_normalized = NEW.po_normalized AND dataset_epoch = NEW.dataset_epoch
        ORDER BY created_at LIMIT 1;
    IF first_ref IS NOT NULL AND first_ref IS DISTINCT FROM NEW.external_ref THEN
        RAISE EXCEPTION 'a replacement intent keeps the logical order''s external reference'
            USING ERRCODE = 'check_violation', CONSTRAINT = 'submission_intents_same_ref';
    END IF;
    RETURN NEW;
END $$;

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
               AND po_normalized = i.po_normalized AND dataset_epoch = i.dataset_epoch) THEN
        RAISE EXCEPTION 'a submission conflict is open on this PO: no dispatch' USING ERRCODE = 'check_violation',
            CONSTRAINT = 'submission_attempts_no_conflict';
    END IF;
    RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION submission_record_rejection(p_intent uuid, p_actor text, p_reasons jsonb) RETURNS jsonb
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
        WHERE scope = i.scope AND customer_id = i.customer_id AND po_normalized = i.po_normalized
          AND dataset_epoch = i.dataset_epoch;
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

CREATE OR REPLACE FUNCTION conflict_verify_episodes_bind() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM submission_intents WHERE id = NEW.intent_id AND case_id = NEW.case_id
                   AND scope = NEW.scope AND customer_id = NEW.customer_id AND po_normalized = NEW.po_normalized
                   AND dataset_epoch = NEW.dataset_epoch) THEN
        RAISE EXCEPTION 'a verification episode names its intent''s own case and PO identity'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION submission_conflict_resolutions_bind() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM submission_intents WHERE id = NEW.intent_id AND case_id = NEW.case_id
                   AND scope = NEW.scope AND customer_id = NEW.customer_id AND po_normalized = NEW.po_normalized
                   AND dataset_epoch = NEW.dataset_epoch) THEN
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
            AND customer_id = NEW.customer_id AND po_normalized = NEW.po_normalized
            AND dataset_epoch = NEW.dataset_epoch) THEN
        RAISE EXCEPTION 'a resolution''s episode is on its own PO identity' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;

-- A resolution closes only conflicts of its own epoch (they are on its intent's PO identity).
CREATE FUNCTION submission_conflict_resolution_items_epoch() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM submission_conflicts c JOIN submission_conflict_resolutions r
                   ON r.id = NEW.resolution_id WHERE c.id = NEW.conflict_id AND c.dataset_epoch = r.dataset_epoch) THEN
        RAISE EXCEPTION 'a resolution closes conflicts of its own dataset epoch only' USING ERRCODE = 'check_violation',
            CONSTRAINT = 'submission_conflict_resolution_items_epoch';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER submission_conflict_resolution_items_epoch BEFORE INSERT ON submission_conflict_resolution_items
    FOR EACH ROW EXECUTE FUNCTION submission_conflict_resolution_items_epoch();

-- cases_transition: 0014's definition, with the reopening's conflict check scoped to the intent's epoch.
CREATE OR REPLACE FUNCTION cases_transition() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    raw text := current_setting('harbor.transition', true);
    ctx jsonb;
    latest text;
    li record;
    rj record;
    dc record;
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
                   AND po_normalized = li.po_normalized AND dataset_epoch = li.dataset_epoch) THEN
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
    IF NEW.status = 'linked_closed' THEN
        SELECT d.* INTO dc FROM case_link_decisions d
        WHERE d.case_id = OLD.id AND d.link_id = (SELECT max(id) FROM case_links WHERE case_id = OLD.id)
          AND d.decision IN ('apply_amendment', 'dismiss_amendment', 'refer_external', 'reject_same_po');
        IF dc.id IS NULL OR NOT EXISTS (SELECT 1 FROM case_identities WHERE case_id = OLD.id AND role = 'closed'
                                        AND logical_case_id = dc.logical_case_id) THEN
            RAISE EXCEPTION 'case % is closed only by a decision on its latest link', OLD.id
                USING ERRCODE = 'check_violation', CONSTRAINT = 'cases_linked_closed_decided';
        END IF;
    END IF;
    INSERT INTO case_events (case_id, from_status, to_status, actor, reason, ref)
    VALUES (OLD.id, OLD.status, NEW.status, ctx ->> 'actor', ctx ->> 'reason', COALESCE(ctx -> 'ref', '{}'));
    PERFORM set_config('harbor.transition', '', true);
    RETURN NEW;
END $$;

-- --- append-only ------------------------------------------------------------------------------------------------------

DO $$
DECLARE
    t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['dataset_requests', 'dataset_events', 'dataset_seed_calls', 'dataset_seed_answers',
                             'dataset_seedings', 'dataset_fence_holds']
    LOOP
        EXECUTE format('CREATE TRIGGER %I BEFORE UPDATE OR DELETE ON %I FOR EACH ROW EXECUTE FUNCTION refuse_change()',
                       t || '_immutable', t);
        EXECUTE format('CREATE TRIGGER %I BEFORE TRUNCATE ON %I FOR EACH STATEMENT EXECUTE FUNCTION refuse_truncate()',
                       t || '_no_truncate', t);
    END LOOP;
END $$;
