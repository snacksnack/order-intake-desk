-- RC1-772: pause and resume submission dispatch (ADR 0030; PRD NF-07, AT-31).
--
-- 1. dispatch_control_events: the only record of pause state, append-only. The current state of a scope is its
--    latest event; there is no mutable state row. The database keeps the chain linear per scope: one root (seq 1),
--    every later event names its same-scope predecessor at seq - 1, a position is taken once (so an insert naming a
--    stale predecessor collides with the head that replaced it), and actions alternate starting with a pause.
-- 2. dispatch_pause_holds: one row per claim whose POST the pause withheld, written in the transaction that withheld
--    it. It names the pause event, the claim's fencing token and budget window, and what happened to the job.
-- 3. dispatch_paused(scope): the scope's current state, for the claim query. The guard itself is the check in the
--    transaction that authorizes a dispatch (harbor.dispatch_control), not this function.

CREATE TABLE dispatch_control_events (
    id                 bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    scope              text NOT NULL CHECK (length(scope) BETWEEN 1 AND 200),
    seq                integer NOT NULL CHECK (seq >= 1),
    action             text NOT NULL CHECK (action IN ('pause', 'resume')),
    follows            bigint,
    follows_seq        integer,
    actor              text NOT NULL CHECK (actor ~ '^okta:.+$' OR actor = 'dev:local'),
    client_request_id  text NOT NULL CHECK (length(client_request_id) BETWEEN 8 AND 200),
    reason             text NOT NULL CHECK (reason = btrim(reason) AND length(reason) BETWEEN 3 AND 500),
    request_id         text,
    created_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (scope, seq),                                   -- one root per scope; each position taken once
    UNIQUE (scope, id),
    UNIQUE (scope, id, seq),
    UNIQUE (actor, client_request_id),                     -- a request id names one request, any scope or action
    CHECK ((seq = 1) = (follows IS NULL)),
    CHECK ((follows IS NULL) = (follows_seq IS NULL)),
    CHECK (follows_seq IS NULL OR follows_seq = seq - 1),
    CHECK ((action = 'pause') = (seq % 2 = 1)),            -- pause, resume, pause, ...
    FOREIGN KEY (scope, follows, follows_seq) REFERENCES dispatch_control_events (scope, id, seq)
);
CREATE TRIGGER dispatch_control_events_immutable BEFORE UPDATE OR DELETE ON dispatch_control_events
    FOR EACH ROW EXECUTE FUNCTION refuse_change();
CREATE TRIGGER dispatch_control_events_no_truncate BEFORE TRUNCATE ON dispatch_control_events
    FOR EACH STATEMENT EXECUTE FUNCTION refuse_truncate();

CREATE FUNCTION dispatch_paused(p_scope text) RETURNS boolean LANGUAGE sql STABLE AS $$
    SELECT coalesce((SELECT action = 'pause' FROM dispatch_control_events WHERE scope = p_scope
                     ORDER BY seq DESC LIMIT 1), false)
$$;

CREATE TABLE dispatch_pause_holds (
    id                 bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    job_id             bigint NOT NULL REFERENCES jobs (id),
    fencing_token      bigint NOT NULL,            -- the claim the pause stopped
    window_started_at  timestamptz NOT NULL,       -- the budget window that claim belonged to
    intent_id          uuid NOT NULL REFERENCES submission_intents (id),
    case_id            uuid NOT NULL REFERENCES cases (id),
    scope              text NOT NULL,
    pause_event_id     bigint NOT NULL,
    disposition        text NOT NULL CHECK (disposition IN ('parked', 'lookup_scheduled', 'exhausted')),
    intent_status      text NOT NULL,
    not_before         timestamptz,                -- the next lookup-only claim, for lookup_scheduled
    created_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (job_id, fencing_token),
    CHECK ((disposition = 'lookup_scheduled') = (not_before IS NOT NULL)),
    FOREIGN KEY (scope, pause_event_id) REFERENCES dispatch_control_events (scope, id)
);
CREATE INDEX dispatch_pause_holds_by_case ON dispatch_pause_holds (case_id, id);
CREATE INDEX dispatch_pause_holds_by_job ON dispatch_pause_holds (job_id, window_started_at);
CREATE INDEX dispatch_pause_holds_by_event ON dispatch_pause_holds (pause_event_id);

-- A hold names a pause event (not a resume) and the job's own intent, case and scope.
CREATE FUNCTION dispatch_pause_holds_match() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM dispatch_control_events WHERE id = NEW.pause_event_id AND action = 'pause') THEN
        RAISE EXCEPTION 'a dispatch pause hold must name a pause event' USING ERRCODE = 'check_violation';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM jobs j JOIN cases c ON c.id = j.case_id
                   WHERE j.id = NEW.job_id AND j.kind = 'submit' AND j.intent_id = NEW.intent_id
                     AND j.case_id = NEW.case_id AND c.scope = NEW.scope) THEN
        RAISE EXCEPTION 'a dispatch pause hold must match its job''s intent, case and scope'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER dispatch_pause_holds_match BEFORE INSERT ON dispatch_pause_holds
    FOR EACH ROW EXECUTE FUNCTION dispatch_pause_holds_match();
CREATE TRIGGER dispatch_pause_holds_immutable BEFORE UPDATE OR DELETE ON dispatch_pause_holds
    FOR EACH ROW EXECUTE FUNCTION refuse_change();
CREATE TRIGGER dispatch_pause_holds_no_truncate BEFORE TRUNCATE ON dispatch_pause_holds
    FOR EACH STATEMENT EXECUTE FUNCTION refuse_truncate();
