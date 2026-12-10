-- RC1-761: a reviewer decides an amendment, a PO collision or a now-equal repeat (ADR 0024; PRD IN-07, AP-05,
-- section 5.4; AT-14/15).
--
-- A decision is made on the secondary case's latest link and names the two revisions that link compared. It is written
-- in one transaction with what it does: the secondary closes (`linked_closed`, or `linked_repeat` for a proven repeat),
-- an applied amendment becomes a new revision on the logical case, a confirmed collision is compared again by content.
-- Lock order (unchanged): job, intent, case, identity. A decision takes no job or intent row; in the case slot it takes
-- both case rows FOR NO KEY UPDATE in ascending id order, then the identity key.

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM case_link_decisions) THEN
        RAISE EXCEPTION 'case_link_decisions has rows written before RC1-761; review them before migrating';
    END IF;
END $$;

-- --- states, roles and the edge ---------------------------------------------------------------------------------------

ALTER TABLE cases DROP CONSTRAINT cases_status_check;
ALTER TABLE cases ADD CONSTRAINT cases_status_check CHECK (status IN (
    'received', 'extracting', 'draft_ready', 'technical_hold', 'needs_manual',
    'approved', 'submitting', 'outcome_unknown', 'submitted', 'rejected', 'submission_rejected', 'linked_repeat',
    'submission_hold', 'linked_closed'));

INSERT INTO case_transitions (from_status, to_status) VALUES ('draft_ready', 'linked_closed');

-- `closed`: the secondary of a decided link. It owns nothing and stays attached to its logical case for history.
ALTER TABLE case_identities DROP CONSTRAINT case_identities_role_check;
ALTER TABLE case_identities ADD CONSTRAINT case_identities_role_check
    CHECK (role IN ('none', 'logical', 'linked', 'repeat', 'released', 'closed'));
ALTER TABLE case_identities DROP CONSTRAINT case_identities_check;
ALTER TABLE case_identities ADD CONSTRAINT case_identities_attached
    CHECK ((role IN ('linked', 'repeat', 'closed')) = (logical_case_id IS NOT NULL));

ALTER TABLE case_links ADD CONSTRAINT case_links_id_pair UNIQUE (id, case_id, logical_case_id);

-- --- decisions ---------------------------------------------------------------------------------------------------------

ALTER TABLE case_link_decisions ALTER COLUMN evidence TYPE jsonb USING to_jsonb(evidence);
ALTER TABLE case_link_decisions
    ADD COLUMN case_id            uuid NOT NULL REFERENCES cases (id),
    ADD COLUMN logical_case_id    uuid NOT NULL REFERENCES cases (id),
    ADD COLUMN scope              text NOT NULL,
    ADD COLUMN client_request_id  text NOT NULL CHECK (length(client_request_id) BETWEEN 8 AND 200),
    ADD COLUMN fingerprint        char(64) NOT NULL CHECK (fingerprint ~ '^[0-9a-f]{64}$'),
    ADD COLUMN request_id         text;
ALTER TABLE case_link_decisions
    ADD CONSTRAINT case_link_decisions_decision_check CHECK (decision IN (
        'apply_amendment', 'dismiss_amendment', 'refer_external', 'confirm_same_po', 'reject_same_po',
        'close_repeat')),
    ADD CONSTRAINT case_link_decisions_actor_check CHECK (actor ~ '^okta:.+$' OR actor = 'dev:local'),
    ADD CONSTRAINT case_link_decisions_reason_check CHECK (length(btrim(reason)) BETWEEN 3 AND 500),
    ADD CONSTRAINT case_link_decisions_evidence_check CHECK (jsonb_typeof(evidence) = 'array'),
    ADD CONSTRAINT case_link_decisions_request UNIQUE (actor, client_request_id),
    ADD CONSTRAINT case_link_decisions_secondary UNIQUE (id, case_id),
    ADD CONSTRAINT case_link_decisions_logical UNIQUE (id, logical_case_id),
    ADD CONSTRAINT case_link_decisions_pair FOREIGN KEY (link_id, case_id, logical_case_id)
        REFERENCES case_links (id, case_id, logical_case_id);
ALTER TABLE case_link_decisions ALTER COLUMN created_at SET DEFAULT clock_timestamp();

-- A confirmed collision is compared again by content: the replacement link names the decision it carries out.
ALTER TABLE case_links ADD COLUMN confirms_decision_id bigint UNIQUE REFERENCES case_link_decisions (id);
ALTER TABLE case_links ADD CONSTRAINT case_links_confirms_kind
    CHECK (confirms_decision_id IS NULL OR kind IN ('repeat_content', 'possible_amendment', 'external_amendment'));

-- What the record says must be true when it is written, under the identity key's lock: the link is the secondary's
-- latest, its two revisions are both cases' current heads, the secondary is an open linked case of that logical case,
-- and the decision is one the link's kind and the logical case's current status allow.
CREATE FUNCTION case_link_decisions_bind() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    l record;
    s record;
    lc record;
    ci record;
    latest bigint;
BEGIN
    SELECT * INTO l FROM case_links WHERE id = NEW.link_id;
    SELECT * INTO ci FROM case_identities WHERE case_id = NEW.case_id;
    IF ci.customer_id IS NOT NULL THEN
        PERFORM identity_xact_lock(ci.scope, ci.customer_id, ci.po_normalized);
    END IF;
    SELECT status, scope INTO s FROM cases WHERE id = NEW.case_id;
    SELECT status INTO lc FROM cases WHERE id = NEW.logical_case_id;
    SELECT max(id) INTO latest FROM case_links WHERE case_id = NEW.case_id;
    IF latest IS DISTINCT FROM NEW.link_id THEN
        RAISE EXCEPTION 'decision on link %: not the latest link of case %', NEW.link_id, NEW.case_id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'case_link_decisions_latest_link';
    END IF;
    IF NEW.case_revision_id IS DISTINCT FROM
            (SELECT id FROM revisions WHERE case_id = NEW.case_id ORDER BY number DESC LIMIT 1)
       OR NEW.logical_revision_id IS DISTINCT FROM
            (SELECT id FROM revisions WHERE case_id = NEW.logical_case_id ORDER BY number DESC LIMIT 1) THEN
        RAISE EXCEPTION 'decision on link %: the revisions it compared are no longer current', NEW.link_id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'case_link_decisions_current_revisions';
    END IF;
    IF s.status IS DISTINCT FROM 'draft_ready' OR s.scope IS DISTINCT FROM NEW.scope
       OR ci.role IS DISTINCT FROM 'linked' OR ci.logical_case_id IS DISTINCT FROM NEW.logical_case_id THEN
        RAISE EXCEPTION 'decision on link %: case % is not an open linked case of %', NEW.link_id, NEW.case_id,
            NEW.logical_case_id USING ERRCODE = 'check_violation', CONSTRAINT = 'case_link_decisions_open_secondary';
    END IF;
    IF NOT ((l.kind = 'possible_amendment' AND NEW.decision IN ('apply_amendment', 'dismiss_amendment',
                                                                'refer_external'))
            OR (l.kind = 'external_amendment' AND NEW.decision IN ('dismiss_amendment', 'refer_external'))
            OR (l.kind = 'po_collision' AND NEW.decision IN ('confirm_same_po', 'reject_same_po'))
            OR (l.kind = 'repeat_content' AND NEW.decision = 'close_repeat'))
       OR (NEW.decision = 'apply_amendment' AND lc.status IS DISTINCT FROM 'draft_ready')
       OR (NEW.decision = 'refer_external' AND lc.status IS DISTINCT FROM 'submitted') THEN
        RAISE EXCEPTION 'decision % is not allowed on a % link while the logical case is %', NEW.decision, l.kind,
            lc.status USING ERRCODE = 'check_violation', CONSTRAINT = 'case_link_decisions_allowed';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER case_link_decisions_bind BEFORE INSERT ON case_link_decisions
    FOR EACH ROW EXECUTE FUNCTION case_link_decisions_bind();

-- --- the amendment revision and the sources it inherits ----------------------------------------------------------------

ALTER TABLE revisions DROP CONSTRAINT revisions_kind_check;
ALTER TABLE revisions ADD CONSTRAINT revisions_kind_check
    CHECK (kind IN ('resolved_draft', 'selection', 'correction', 'carry_forward', 'amendment'));
ALTER TABLE revisions ADD COLUMN link_decision_id bigint UNIQUE;
ALTER TABLE revisions ADD CONSTRAINT revisions_amendment_decision FOREIGN KEY (link_decision_id, case_id)
    REFERENCES case_link_decisions (id, logical_case_id);
ALTER TABLE revisions ADD CONSTRAINT revisions_amendment_shape
    CHECK ((kind = 'amendment') = (link_decision_id IS NOT NULL));

-- An amendment revision carries out an apply decision: its parent is the logical revision the decision compared.
CREATE FUNCTION revisions_amendment_bind() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    d record;
BEGIN
    IF NEW.link_decision_id IS NULL THEN
        RETURN NEW;
    END IF;
    SELECT * INTO d FROM case_link_decisions WHERE id = NEW.link_decision_id;
    IF d.decision IS DISTINCT FROM 'apply_amendment' OR NEW.parent_id IS DISTINCT FROM d.logical_revision_id THEN
        RAISE EXCEPTION 'revision of case % must carry out an apply decision on its parent', NEW.case_id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'revisions_amendment_parent';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER revisions_amendment_bind BEFORE INSERT ON revisions
    FOR EACH ROW EXECUTE FUNCTION revisions_amendment_bind();

-- The secondary's originals an applied amendment cites, by artifact and the exact parse, with the segments quoted.
-- Only these rows make another case's original citable by the logical case's later corrections (as support for an
-- instruction or a selection, never for a transcription), and they exist only once an apply decision commits.
CREATE TABLE case_inherited_sources (
    id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    case_id          uuid NOT NULL REFERENCES cases (id),           -- the logical case that may cite it
    source_case_id   uuid NOT NULL REFERENCES cases (id),           -- the secondary whose original it is
    decision_id      bigint NOT NULL,
    revision_id      bigint NOT NULL,                               -- the amendment revision
    position         integer NOT NULL,
    artifact_sha256  char(64) NOT NULL,
    parser_version   text NOT NULL,
    segments         text[] NOT NULL CHECK (cardinality(segments) >= 1),
    created_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (decision_id, artifact_sha256),
    CHECK (case_id <> source_case_id),
    FOREIGN KEY (decision_id, case_id) REFERENCES case_link_decisions (id, logical_case_id),
    FOREIGN KEY (decision_id, source_case_id) REFERENCES case_link_decisions (id, case_id),
    FOREIGN KEY (case_id, revision_id) REFERENCES revisions (case_id, id),
    FOREIGN KEY (source_case_id, position, parser_version) REFERENCES parsed_documents (case_id, position, parser_version)
);
CREATE INDEX case_inherited_sources_by_case ON case_inherited_sources (case_id);
CREATE TRIGGER case_inherited_sources_immutable BEFORE UPDATE OR DELETE ON case_inherited_sources
    FOR EACH ROW EXECUTE FUNCTION refuse_change();

CREATE FUNCTION case_inherited_sources_bind() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM case_link_decisions d JOIN revisions r ON r.link_decision_id = d.id
                   WHERE d.id = NEW.decision_id AND d.decision = 'apply_amendment' AND r.id = NEW.revision_id) THEN
        RAISE EXCEPTION 'inherited source: decision % is not an applied amendment with revision %', NEW.decision_id,
            NEW.revision_id USING ERRCODE = 'check_violation', CONSTRAINT = 'case_inherited_sources_applied';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM case_artifacts WHERE case_id = NEW.source_case_id AND position = NEW.position
                   AND artifact_sha256 = NEW.artifact_sha256) THEN
        RAISE EXCEPTION 'inherited source: artifact % is not original % of case %', NEW.artifact_sha256,
            NEW.position, NEW.source_case_id USING ERRCODE = 'check_violation',
            CONSTRAINT = 'case_inherited_sources_artifact';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER case_inherited_sources_bind BEFORE INSERT ON case_inherited_sources
    FOR EACH ROW EXECUTE FUNCTION case_inherited_sources_bind();

-- --- what a decision must have done by commit ---------------------------------------------------------------------------

CREATE FUNCTION case_link_decisions_carried_out() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    s record;
    ci record;
    lc text;
    rl record;
    latest bigint;
BEGIN
    SELECT status INTO s FROM cases WHERE id = NEW.case_id;
    SELECT * INTO ci FROM case_identities WHERE case_id = NEW.case_id;
    SELECT status INTO lc FROM cases WHERE id = NEW.logical_case_id;
    IF NEW.decision IN ('apply_amendment', 'dismiss_amendment', 'refer_external', 'reject_same_po') THEN
        IF s.status IS DISTINCT FROM 'linked_closed' OR ci.role IS DISTINCT FROM 'closed'
           OR ci.logical_case_id IS DISTINCT FROM NEW.logical_case_id THEN
            RAISE EXCEPTION 'decision %: case % must end linked_closed and closed', NEW.id, NEW.case_id
                USING ERRCODE = 'check_violation', CONSTRAINT = 'case_link_decisions_closed';
        END IF;
    END IF;
    IF NEW.decision = 'apply_amendment' THEN
        IF NOT EXISTS (SELECT 1 FROM revisions WHERE link_decision_id = NEW.id AND case_id = NEW.logical_case_id)
           OR NOT EXISTS (SELECT 1 FROM case_inherited_sources WHERE decision_id = NEW.id) THEN
            RAISE EXCEPTION 'decision %: an applied amendment needs its revision and its cited sources', NEW.id
                USING ERRCODE = 'check_violation', CONSTRAINT = 'case_link_decisions_applied';
        END IF;
    ELSIF NEW.decision = 'close_repeat' THEN
        IF s.status IS DISTINCT FROM 'linked_repeat' OR ci.role IS DISTINCT FROM 'repeat'
           OR ci.logical_case_id IS DISTINCT FROM NEW.logical_case_id THEN
            RAISE EXCEPTION 'decision %: case % must end linked_repeat and repeat', NEW.id, NEW.case_id
                USING ERRCODE = 'check_violation', CONSTRAINT = 'case_link_decisions_repeat';
        END IF;
    ELSIF NEW.decision = 'confirm_same_po' THEN
        -- The replacement link: the same pair, the same two revisions, classified by content against the logical
        -- case's status at commit, with the comparison it recorded agreeing with its kind.
        SELECT * INTO rl FROM case_links WHERE confirms_decision_id = NEW.id;
        SELECT max(id) INTO latest FROM case_links WHERE case_id = NEW.case_id;
        IF rl.id IS NULL OR rl.case_id IS DISTINCT FROM NEW.case_id
           OR rl.logical_case_id IS DISTINCT FROM NEW.logical_case_id
           OR rl.case_revision_id IS DISTINCT FROM NEW.case_revision_id
           OR rl.logical_revision_id IS DISTINCT FROM NEW.logical_revision_id
           OR rl.id IS DISTINCT FROM latest
           OR rl.detail ->> 'logical_status' IS DISTINCT FROM lc
           OR (rl.kind = 'repeat_content') IS DISTINCT FROM ((rl.detail -> 'comparison' ->> 'repeat')::boolean)
           OR (rl.kind = 'external_amendment') IS DISTINCT FROM (rl.kind <> 'repeat_content' AND lc = 'submitted')
        THEN
            RAISE EXCEPTION 'decision %: a confirmed collision needs its replacement comparison', NEW.id
                USING ERRCODE = 'check_violation', CONSTRAINT = 'case_link_decisions_confirmed';
        END IF;
        IF rl.kind = 'repeat_content' AND (s.status IS DISTINCT FROM 'linked_repeat' OR ci.role IS DISTINCT FROM 'repeat'
                                           OR ci.logical_case_id IS DISTINCT FROM NEW.logical_case_id) THEN
            RAISE EXCEPTION 'decision %: a confirmed repeat must end linked_repeat', NEW.id
                USING ERRCODE = 'check_violation', CONSTRAINT = 'case_link_decisions_confirmed';
        END IF;
        IF rl.kind <> 'repeat_content' AND (s.status IS DISTINCT FROM 'draft_ready' OR ci.role IS DISTINCT FROM 'linked'
                                            OR ci.logical_case_id IS DISTINCT FROM NEW.logical_case_id
                                            OR EXISTS (SELECT 1 FROM case_link_decisions WHERE link_id = rl.id)) THEN
            RAISE EXCEPTION 'decision %: changed content after a confirmed collision stays open and blocking', NEW.id
                USING ERRCODE = 'check_violation', CONSTRAINT = 'case_link_decisions_confirmed';
        END IF;
    END IF;
    RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER case_link_decisions_carried_out AFTER INSERT ON case_link_decisions
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION case_link_decisions_carried_out();

-- --- the case edge ------------------------------------------------------------------------------------------------------

-- 0013's trigger, plus: a case enters `linked_closed` only with a closing decision on its latest link, and its
-- identity already `closed` on that decision's logical case.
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
                   AND po_normalized = li.po_normalized) THEN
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
