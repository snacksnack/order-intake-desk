-- RC1-742: the extraction worker. Parsed documents, every model call and its cost, extraction outcomes, holds.

ALTER TABLE cases DROP CONSTRAINT cases_status_check;
ALTER TABLE cases ADD CONSTRAINT cases_status_check
    CHECK (status IN ('received', 'extracting', 'draft_ready', 'technical_hold', 'needs_manual'));

ALTER TABLE jobs ADD COLUMN hold_reason text;
ALTER TABLE jobs ADD COLUMN resumes integer NOT NULL DEFAULT 0;
CREATE INDEX jobs_running_lease ON jobs (lease_until) WHERE state = 'running';

-- Completed parsing, kept so a resumed job reuses exactly what the model saw (input_hash) without re-parsing.
CREATE TABLE parsed_documents (
    case_id         uuid NOT NULL REFERENCES cases (id),
    position        integer NOT NULL,
    parser_version  text NOT NULL,
    input_hash      char(64) NOT NULL,
    document        jsonb NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (case_id, position, parser_version),
    FOREIGN KEY (case_id, position) REFERENCES case_artifacts (case_id, position)
);

-- Every model call, including ones refused before sending. A paid call is reserved at its worst case before it is
-- sent and settled once with its actual cost; a crash in between leaves the worst case counted against the case.
CREATE TABLE model_calls (
    id                     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    case_id                uuid NOT NULL REFERENCES cases (id),
    job_id                 bigint NOT NULL REFERENCES jobs (id),
    fencing_token          bigint NOT NULL,
    call                   text NOT NULL CHECK (call IN ('extraction')),
    state                  text NOT NULL CHECK (state IN ('reserved', 'settled')),
    attempt                integer NOT NULL,
    model                  text NOT NULL,
    effort                 text NOT NULL,
    max_tokens             integer NOT NULL,
    prompt_version         text NOT NULL,
    schema_version         text NOT NULL,
    parser_version         text NOT NULL,
    input_hash             char(64) NOT NULL,
    budget_version         text NOT NULL,
    price_table_version    text NOT NULL,
    counted_prompt_tokens  integer,
    worst_case_usd         numeric(12, 6) NOT NULL,
    cost_usd               numeric(12, 6),
    usage                  jsonb,
    latency_s              numeric(8, 3),
    stop_reason            text,
    result                 text,
    detail                 text,
    created_at             timestamptz NOT NULL DEFAULT now(),
    settled_at             timestamptz,
    CHECK ((state = 'settled') = (cost_usd IS NOT NULL))
);
CREATE INDEX model_calls_case ON model_calls (case_id);

-- What a case has spent: settled calls at their cost, unsettled reservations at their worst case.
CREATE VIEW case_spend AS
    SELECT case_id, sum(coalesce(cost_usd, worst_case_usd)) AS spent_usd,
           count(*) FILTER (WHERE result IS DISTINCT FROM 'not_sent') AS calls_sent
    FROM model_calls GROUP BY case_id;

CREATE FUNCTION settle_once() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' OR OLD.state <> 'reserved' THEN
        RAISE EXCEPTION 'model_calls rows are settled once and never changed' USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER model_calls_settle_once BEFORE UPDATE OR DELETE ON model_calls
    FOR EACH ROW EXECUTE FUNCTION settle_once();

-- Every extraction outcome, holds included. The latest row is the case's current draft or hold.
CREATE TABLE extraction_results (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    case_id             uuid NOT NULL REFERENCES cases (id),
    job_id              bigint NOT NULL REFERENCES jobs (id),
    fencing_token       bigint NOT NULL,
    status              text NOT NULL CHECK (status IN ('draft', 'technical_hold', 'over_budget', 'refused')),
    hold_reason         text,
    model               text NOT NULL,
    effort              text NOT NULL,
    prompt_version      text NOT NULL,
    schema_version      text NOT NULL,
    parser_version      text NOT NULL,
    input_hash          char(64) NOT NULL,
    budget_version      text NOT NULL,
    draft               jsonb,     -- usable draft: values whose evidence failed are withheld
    raw_output          jsonb,     -- the model's output as received, for audit
    exceptions          jsonb NOT NULL DEFAULT '[]',
    values_checked      integer NOT NULL DEFAULT 0,
    created_at          timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX extraction_results_case ON extraction_results (case_id, id DESC);

CREATE TRIGGER parsed_documents_immutable BEFORE UPDATE OR DELETE ON parsed_documents
    FOR EACH ROW EXECUTE FUNCTION refuse_change();
CREATE TRIGGER extraction_results_immutable BEFORE UPDATE OR DELETE ON extraction_results
    FOR EACH ROW EXECUTE FUNCTION refuse_change();
