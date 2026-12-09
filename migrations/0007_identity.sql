-- RC1-745: repeat deliveries, business identity, amendment links and the case states the freeze needs (PRD IN-07,
-- AP-05, section 5.4). Transitions into approved .. submission_rejected belong to RC1-747/748; linked_repeat is set
-- here, when a later case proves to repeat its logical case.

ALTER TABLE cases DROP CONSTRAINT cases_status_check;
ALTER TABLE cases ADD CONSTRAINT cases_status_check CHECK (status IN (
    'received', 'extracting', 'draft_ready', 'technical_hold', 'needs_manual',
    'approved', 'submitting', 'outcome_unknown', 'submitted', 'rejected', 'submission_rejected', 'linked_repeat'));

-- Several idempotency keys can now answer with one case: a repeat of identical bytes under a new key.
ALTER TABLE intake_requests DROP CONSTRAINT intake_requests_case_id_key;

-- Every arrival of an original, including repeats. `case_id` is the case that first received this artifact in its
-- scope; a case view counts the deliveries of its repeat cases too.
CREATE TABLE deliveries (
    id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    case_id          uuid NOT NULL REFERENCES cases (id),
    artifact_sha256  char(64) NOT NULL REFERENCES artifacts (sha256),
    kind             text NOT NULL CHECK (kind IN ('first', 'repeat_artifact')),
    channel          text NOT NULL,
    submitted_by     text NOT NULL,
    idempotency_key  text,
    filename         text,
    request_id       text,
    received_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX deliveries_by_case ON deliveries (case_id, id);

INSERT INTO deliveries (case_id, artifact_sha256, kind, channel, submitted_by, idempotency_key, filename, request_id,
                        received_at)
SELECT ca.case_id, ca.artifact_sha256, 'first', c.channel, c.submitted_by, ir.idempotency_key, ca.filename,
       ca.delivery ->> 'request_id', c.received_at
FROM case_artifacts ca JOIN cases c ON c.id = ca.case_id
LEFT JOIN intake_requests ir ON ir.case_id = ca.case_id
ORDER BY c.received_at, ca.position;

-- Artifact identity within a scope: the arbiter that collapses concurrent uploads of the same bytes to one case.
CREATE TABLE artifact_identities (
    scope            text NOT NULL,
    artifact_sha256  char(64) NOT NULL REFERENCES artifacts (sha256),
    case_id          uuid NOT NULL REFERENCES cases (id),
    created_at       timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (scope, artifact_sha256)
);
INSERT INTO artifact_identities (scope, artifact_sha256, case_id)
SELECT DISTINCT ON (c.scope, ca.artifact_sha256) c.scope, ca.artifact_sha256, ca.case_id
FROM case_artifacts ca JOIN cases c ON c.id = ca.case_id
ORDER BY c.scope, ca.artifact_sha256, c.received_at, c.id;

-- Business identity: current state, one row per case, changed only by harbor.identity under the key's advisory lock.
-- History is in case_links. At most one logical case per (scope, customer, normalized PO).
CREATE TABLE case_identities (
    case_id          uuid PRIMARY KEY REFERENCES cases (id),
    scope            text NOT NULL,
    customer_id      text,
    po_original      text,
    po_normalized    text,
    po_norm_version  text NOT NULL,
    revision_id      bigint NOT NULL REFERENCES revisions (id),
    role             text NOT NULL CHECK (role IN ('none', 'logical', 'linked', 'repeat')),
    logical_case_id  uuid REFERENCES cases (id),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    CHECK ((role IN ('linked', 'repeat')) = (logical_case_id IS NOT NULL)),
    CHECK (role = 'none' OR (customer_id IS NOT NULL AND po_normalized IS NOT NULL))
);
CREATE UNIQUE INDEX case_identities_one_logical ON case_identities (scope, customer_id, po_normalized)
    WHERE role = 'logical';
CREATE INDEX case_identities_by_logical ON case_identities (logical_case_id) WHERE logical_case_id IS NOT NULL;

-- How a case relates to the logical case for its identity, appended at every comparison. Each link names the two
-- revisions it compared; the latest link per case is the current one.
CREATE TABLE case_links (
    id                   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    case_id              uuid NOT NULL REFERENCES cases (id),
    logical_case_id      uuid NOT NULL REFERENCES cases (id),
    kind                 text NOT NULL CHECK (kind IN ('repeat_content', 'possible_amendment', 'po_collision',
                                                       'external_amendment', 'released')),
    case_revision_id     bigint,
    logical_revision_id  bigint,
    detail               jsonb NOT NULL,
    created_by           text NOT NULL,
    created_at           timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (case_id, case_revision_id) REFERENCES revisions (case_id, id),
    FOREIGN KEY (logical_case_id, logical_revision_id) REFERENCES revisions (case_id, id),
    CHECK (kind = 'released' OR (case_revision_id IS NOT NULL AND logical_revision_id IS NOT NULL)),
    CHECK (case_id <> logical_case_id),
    UNIQUE (id, case_revision_id, logical_revision_id)
);
CREATE INDEX case_links_by_case ON case_links (case_id, id DESC);

-- A reviewer's decision on one link (written by RC1-761). It names the same two revisions as the link, so a decision
-- on an older comparison cannot settle a newer one.
CREATE TABLE case_link_decisions (
    id                   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    link_id              bigint NOT NULL UNIQUE,
    case_revision_id     bigint NOT NULL,
    logical_revision_id  bigint NOT NULL,
    decision             text NOT NULL,
    actor                text NOT NULL,
    reason               text NOT NULL,
    evidence             text NOT NULL,
    created_at           timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (link_id, case_revision_id, logical_revision_id)
        REFERENCES case_links (id, case_revision_id, logical_revision_id)
);

CREATE TRIGGER deliveries_immutable BEFORE UPDATE OR DELETE ON deliveries
    FOR EACH ROW EXECUTE FUNCTION refuse_change();
CREATE TRIGGER artifact_identities_immutable BEFORE UPDATE OR DELETE ON artifact_identities
    FOR EACH ROW EXECUTE FUNCTION refuse_change();
CREATE TRIGGER case_links_immutable BEFORE UPDATE OR DELETE ON case_links
    FOR EACH ROW EXECUTE FUNCTION refuse_change();
CREATE TRIGGER case_link_decisions_immutable BEFORE UPDATE OR DELETE ON case_link_decisions
    FOR EACH ROW EXECUTE FUNCTION refuse_change();
