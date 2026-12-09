-- RC1-743: immutable draft revisions (PRD AP-01). Revision 1 is the resolved extraction draft; each case-specific
-- selection appends the next one. Validation (744), review (746) and approval (747) build on these rows.

CREATE TABLE revisions (
    id                    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    case_id               uuid NOT NULL REFERENCES cases (id),
    number                integer NOT NULL CHECK (number >= 1),
    parent_id             bigint REFERENCES revisions (id),
    extraction_result_id  bigint NOT NULL REFERENCES extraction_results (id),
    kind                  text NOT NULL CHECK (kind IN ('resolved_draft', 'selection')),
    payload               jsonb NOT NULL,      -- complete normalized draft: extraction, selections, resolution
    payload_sha256        char(64) NOT NULL CHECK (payload_sha256 ~ '^[0-9a-f]{64}$'),
    source_set            jsonb NOT NULL,      -- artifact hashes and the parsed input hash the draft came from
    rule_versions         jsonb NOT NULL,      -- resolver, reference data, extraction schema/prompt/parser
    created_by            text NOT NULL,
    reason                text,
    created_at            timestamptz NOT NULL DEFAULT now(),
    UNIQUE (case_id, number),                  -- two writers basing on the same revision: one wins, one conflicts
    CHECK ((number = 1) = (parent_id IS NULL)),
    CHECK ((kind = 'resolved_draft') = (number = 1))
);

CREATE TRIGGER revisions_immutable BEFORE UPDATE OR DELETE ON revisions
    FOR EACH ROW EXECUTE FUNCTION refuse_change();
