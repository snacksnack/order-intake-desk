-- RC1-746: reviewer corrections and exception history (ADR 0018). A correction is a new immutable revision; the
-- history of each blocker across revisions and revalidations is appended here and never rewritten.

ALTER TABLE revisions DROP CONSTRAINT revisions_kind_check;
ALTER TABLE revisions ADD CONSTRAINT revisions_kind_check
    CHECK (kind IN ('resolved_draft', 'selection', 'correction'));

-- One row per report whose exceptions were compared with the case's history: which report it was compared with,
-- and whether a new revision or a revalidation of the same revision lies between them.
CREATE TABLE exception_history_runs (
    report_id           bigint PRIMARY KEY,
    revision_id         bigint NOT NULL,
    case_id             uuid NOT NULL REFERENCES cases (id),
    previous_report_id  bigint REFERENCES validation_reports (id),
    trigger             text NOT NULL CHECK (trigger IN ('first', 'revision', 'revalidation')),
    created_at          timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (report_id, revision_id) REFERENCES validation_reports (id, revision_id),
    CHECK ((trigger = 'first') = (previous_report_id IS NULL))
);
CREATE INDEX exception_history_runs_by_case ON exception_history_runs (case_id, report_id DESC);

CREATE TABLE exception_events (
    id                      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    case_id                 uuid NOT NULL REFERENCES cases (id),
    report_id               bigint NOT NULL REFERENCES exception_history_runs (report_id),
    exception_key           text NOT NULL,
    event                   text NOT NULL CHECK (event IN ('opened', 'reopened', 'resolved', 'superseded')),
    code                    text NOT NULL,
    rule                    text NOT NULL,
    line                    integer,
    field                   text,
    sku                     text,
    cause                   text NOT NULL CHECK (cause IN ('first_validation', 'correction', 'facts', 'mixed',
                                                           'uncertain', 'dependency')),
    caused_by_revision_id   bigint REFERENCES revisions (id),
    actor                   text,               -- only when a reviewer's revision changed this rule's inputs
    reason                  text,
    detail                  jsonb NOT NULL,
    created_at              timestamptz NOT NULL DEFAULT now(),
    UNIQUE (report_id, exception_key),
    CHECK ((cause IN ('correction', 'mixed')) = (caused_by_revision_id IS NOT NULL))
);
CREATE INDEX exception_events_by_case ON exception_events (case_id, exception_key, id);

CREATE TRIGGER exception_history_runs_immutable BEFORE UPDATE OR DELETE ON exception_history_runs
    FOR EACH ROW EXECUTE FUNCTION refuse_change();
CREATE TRIGGER exception_events_immutable BEFORE UPDATE OR DELETE ON exception_events
    FOR EACH ROW EXECUTE FUNCTION refuse_change();
