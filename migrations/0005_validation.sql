-- RC1-744: immutable validation reports (PRD section 9, AP-01). Each report checks exactly one revision; a refresh
-- writes a new report and never rewrites the draft. Exceptions are rows of the report that raised them; their
-- resolution history (RC1-746) is appended elsewhere, never written here.

-- A validate job per revision, on the same jobs table and queue as extraction (ADR 0004).
ALTER TABLE jobs ADD COLUMN revision_id bigint REFERENCES revisions (id);
ALTER TABLE jobs DROP CONSTRAINT jobs_kind_check;
ALTER TABLE jobs ADD CONSTRAINT jobs_kind_check CHECK (kind IN ('extract', 'validate'));
ALTER TABLE jobs ADD CONSTRAINT jobs_revision_matches_kind CHECK ((kind = 'validate') = (revision_id IS NOT NULL));
ALTER TABLE jobs DROP CONSTRAINT jobs_case_id_kind_key;
CREATE UNIQUE INDEX jobs_one_extract_per_case ON jobs (case_id) WHERE kind = 'extract';
CREATE UNIQUE INDEX jobs_one_validate_per_revision ON jobs (revision_id) WHERE kind = 'validate';

-- Lets a report's foreign key prove its revision belongs to the same case.
ALTER TABLE revisions ADD CONSTRAINT revisions_case_id_id_key UNIQUE (case_id, id);

CREATE TABLE validation_reports (
    id                 bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    case_id            uuid NOT NULL,
    revision_id        bigint NOT NULL,
    ruleset_version    text NOT NULL,
    reference_version  text NOT NULL,
    facts              jsonb NOT NULL,            -- source, observed_at, versions
    facts_observed_at  timestamptz NOT NULL,      -- RC1-747 compares this with the freshness limit at approval
    validated_at       timestamptz NOT NULL,
    complete           boolean NOT NULL,
    approvable         boolean NOT NULL,
    report             jsonb NOT NULL,            -- checks, exceptions, warnings, the normalized order preview
    report_sha256      char(64) NOT NULL CHECK (report_sha256 ~ '^[0-9a-f]{64}$'),
    created_by         text NOT NULL,
    created_at         timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (case_id, revision_id) REFERENCES revisions (case_id, id),
    CHECK (NOT approvable OR complete),
    UNIQUE (id, revision_id)
);
CREATE INDEX validation_reports_by_revision ON validation_reports (revision_id, id DESC);

CREATE TABLE validation_exceptions (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    report_id       bigint NOT NULL,
    revision_id     bigint NOT NULL,
    exception_key   text NOT NULL,                -- stable across runs for the same code, rule and scope
    code            text NOT NULL,
    rule            text NOT NULL,
    severity        text NOT NULL CHECK (severity IN ('blocking', 'warning')),
    outcome         text NOT NULL CHECK (outcome IN ('fail', 'unknown')),
    line            integer,
    field           text,
    sku             text,
    scope           jsonb NOT NULL,               -- every source line the exception covers
    message         text NOT NULL,
    detail          jsonb NOT NULL,
    evidence        jsonb NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (report_id, revision_id) REFERENCES validation_reports (id, revision_id),
    UNIQUE (report_id, exception_key)
);

CREATE TRIGGER validation_reports_immutable BEFORE UPDATE OR DELETE ON validation_reports
    FOR EACH ROW EXECUTE FUNCTION refuse_change();
CREATE TRIGGER validation_exceptions_immutable BEFORE UPDATE OR DELETE ON validation_exceptions
    FOR EACH ROW EXECUTE FUNCTION refuse_change();
