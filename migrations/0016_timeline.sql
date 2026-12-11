-- RC1-750: the case audit timeline (ADR 0029; PRD AP-06). Three things:
--
-- 1. revalidation_requests: who asked for a revalidation. Until now the requester was only on the mutable jobs row.
-- 2. BEFORE TRUNCATE guards on every append-only table, as defense in depth. Ordinary UPDATE, DELETE and TRUNCATE are
--    refused while the triggers are enabled. The runtime role owns these tables (RC1-778), so it can disable the
--    triggers and bypass that protection: this is an application-enforced log, not protection from the owner.
-- 3. timeline_snapshots: temporary, materialized pages of one case's timeline. Not audit records: they expire and
--    are deleted, and nothing reads them except the timeline endpoint.

-- --- revalidation requests -----------------------------------------------------------------------------------------

-- One row per accepted revalidation request, written in the request's transaction. `outcome` says whether the
-- request queued a job or found one already pending for the revision (then `job_id` is that pending job, and no other
-- job was created). A refused request writes nothing.
CREATE TABLE revalidation_requests (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    case_id      uuid NOT NULL REFERENCES cases (id),
    revision_id  bigint NOT NULL,
    job_id       bigint NOT NULL REFERENCES jobs (id),
    outcome      text NOT NULL CHECK (outcome IN ('queued', 'already_pending')),
    actor        text NOT NULL CHECK (actor ~ '^okta:.+$' OR actor = 'dev:local'),
    request_id   text,
    created_at   timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (case_id, revision_id) REFERENCES revisions (case_id, id)
);
CREATE INDEX revalidation_requests_by_case ON revalidation_requests (case_id, id);
CREATE TRIGGER revalidation_requests_immutable BEFORE UPDATE OR DELETE ON revalidation_requests
    FOR EACH ROW EXECUTE FUNCTION refuse_change();

-- --- TRUNCATE guards ---------------------------------------------------------------------------------------------------

-- Row triggers do not fire on TRUNCATE. A statement trigger on each table does, including the tables a
-- TRUNCATE ... CASCADE reaches through foreign keys.
CREATE FUNCTION refuse_truncate() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% is append-only: TRUNCATE refused', TG_TABLE_NAME USING ERRCODE = 'insufficient_privilege';
END $$;

DO $$
DECLARE
    t text;
BEGIN
    FOREACH t IN ARRAY ARRAY[
        'artifacts', 'case_artifacts', 'intake_requests', 'parsed_documents', 'extraction_results', 'model_calls',
        'revisions', 'validation_reports', 'validation_exceptions', 'deliveries', 'artifact_identities', 'case_links',
        'case_link_decisions', 'case_inherited_sources', 'exception_history_runs', 'exception_events',
        'case_transitions', 'case_events', 'approvals', 'approval_requests', 'submission_intents',
        'submission_attempts', 'submission_attempt_outcomes', 'submission_lookups', 'submission_lookup_outcomes',
        'submission_conflicts', 'submission_resumes', 'approval_invalidations', 'case_reopenings', 'case_rejections',
        'artifact_access', 'revalidation_requests']
    LOOP
        EXECUTE format('CREATE TRIGGER %I BEFORE TRUNCATE ON %I FOR EACH STATEMENT EXECUTE FUNCTION refuse_truncate()',
                       t || '_no_truncate', t);
    END LOOP;
END $$;

-- --- timeline snapshots (temporary) ------------------------------------------------------------------------------------

-- A first page captures the whole ordered, whitelisted timeline under one database snapshot; later pages read this
-- fixed copy by position. Bound to the case and scope; every request is authorized again. Expired rows are deleted
-- (entries cascade). No database transaction stays open between HTTP requests.
CREATE TABLE timeline_snapshots (
    id           uuid PRIMARY KEY,
    case_id      uuid NOT NULL REFERENCES cases (id),
    scope        text NOT NULL,
    captured_by  text NOT NULL,
    captured_at  timestamptz NOT NULL,
    expires_at   timestamptz NOT NULL,
    entry_count  integer NOT NULL CHECK (entry_count >= 0),
    CHECK (expires_at > captured_at)
);
CREATE INDEX timeline_snapshots_expiry ON timeline_snapshots (expires_at);
CREATE INDEX timeline_snapshots_by_actor ON timeline_snapshots (captured_by, expires_at);

CREATE TABLE timeline_snapshot_entries (
    snapshot_id  uuid NOT NULL REFERENCES timeline_snapshots (id) ON DELETE CASCADE,
    position     integer NOT NULL CHECK (position >= 0),
    entry        jsonb NOT NULL,
    PRIMARY KEY (snapshot_id, position)
);
