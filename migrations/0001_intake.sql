-- RC1-741: intake cases, immutable originals, upload intents and the processing job.

CREATE TABLE cases (
    id            uuid PRIMARY KEY,
    channel       text NOT NULL CHECK (channel IN ('upload', 'paste')),
    status        text NOT NULL DEFAULT 'received' CHECK (status IN ('received')),
    submitted_by  text NOT NULL,
    received_at   timestamptz NOT NULL DEFAULT now()
);

-- One row per distinct original, keyed by our own SHA-256 (never the storage ETag). Rows are never changed.
CREATE TABLE artifacts (
    sha256        char(64) PRIMARY KEY CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    object_key    text NOT NULL UNIQUE,
    size_bytes    bigint NOT NULL CHECK (size_bytes > 0),
    media_type    text NOT NULL,
    pages         integer,
    stored_at     timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE case_artifacts (
    case_id         uuid NOT NULL REFERENCES cases (id),
    position        integer NOT NULL CHECK (position >= 1),
    artifact_sha256 char(64) NOT NULL REFERENCES artifacts (sha256),
    filename        text,
    delivery        jsonb NOT NULL,   -- how it arrived: channel, declared type, size, received_at, request id
    PRIMARY KEY (case_id, position)
);

-- The upload intent: retrying the same key returns the same case. A key is scoped to its submitter.
CREATE TABLE intake_requests (
    submitted_by     text NOT NULL,
    idempotency_key  text NOT NULL CHECK (length(idempotency_key) BETWEEN 8 AND 200),
    request_sha256   char(64) NOT NULL,
    case_id          uuid NOT NULL UNIQUE REFERENCES cases (id),
    created_at       timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (submitted_by, idempotency_key)
);

CREATE TABLE jobs (
    id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    case_id        uuid NOT NULL REFERENCES cases (id),
    kind           text NOT NULL CHECK (kind IN ('extract')),
    state          text NOT NULL DEFAULT 'queued' CHECK (state IN ('queued', 'running', 'done', 'held')),
    attempts       integer NOT NULL DEFAULT 0,
    fencing_token  bigint NOT NULL DEFAULT 0,
    lease_until    timestamptz,
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now(),
    UNIQUE (case_id, kind)
);
CREATE INDEX jobs_queued ON jobs (created_at) WHERE state = 'queued';

-- Originals are immutable: the database refuses to change or remove what was received.
CREATE FUNCTION refuse_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% is append-only', TG_TABLE_NAME USING ERRCODE = 'insufficient_privilege';
END $$;
CREATE TRIGGER artifacts_immutable BEFORE UPDATE OR DELETE ON artifacts
    FOR EACH ROW EXECUTE FUNCTION refuse_change();
CREATE TRIGGER case_artifacts_immutable BEFORE UPDATE OR DELETE ON case_artifacts
    FOR EACH ROW EXECUTE FUNCTION refuse_change();
CREATE TRIGGER intake_requests_immutable BEFORE UPDATE OR DELETE ON intake_requests
    FOR EACH ROW EXECUTE FUNCTION refuse_change();
