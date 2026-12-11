-- RC1-762: originals are opened only through presigned GET URLs (ADR 0025). Every URL handed out is recorded here
-- first: the row commits before the URL is returned, so no URL exists without its audit row. The URL itself and its
-- signature are never stored. No case state changes.
--
-- A case may open its own originals and the ones an applied amendment granted it (case_inherited_sources). The
-- binding trigger checks that again here, so a row can only ever name an original the case may see.

CREATE TABLE artifact_access (
    id                   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    case_id              uuid NOT NULL REFERENCES cases (id),     -- the case the original was opened through
    scope                text NOT NULL,
    actor                text NOT NULL CHECK (actor ~ '^okta:.+$' OR actor = 'dev:local'),
    artifact_sha256      char(64) NOT NULL REFERENCES artifacts (sha256),
    via                  text NOT NULL CHECK (via IN ('own', 'inherited')),
    source_case_id       uuid NOT NULL,                           -- the case whose original it is
    position             integer NOT NULL,
    inherited_source_id  bigint REFERENCES case_inherited_sources (id),
    signed_at            timestamptz NOT NULL,                    -- X-Amz-Date of the signature
    expires_at           timestamptz NOT NULL,
    request_id           text,
    created_at           timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (source_case_id, position) REFERENCES case_artifacts (case_id, position),
    CONSTRAINT artifact_access_own CHECK ((via = 'own') = (inherited_source_id IS NULL)),
    CONSTRAINT artifact_access_own_case CHECK (via <> 'own' OR source_case_id = case_id),
    CONSTRAINT artifact_access_lifetime CHECK (expires_at = signed_at + interval '120 seconds')
);
-- The per-actor rate window is counted from this index.
CREATE INDEX artifact_access_by_actor ON artifact_access (actor, created_at);
CREATE INDEX artifact_access_by_case ON artifact_access (case_id, id);
CREATE TRIGGER artifact_access_immutable BEFORE UPDATE OR DELETE ON artifact_access
    FOR EACH ROW EXECUTE FUNCTION refuse_change();

CREATE FUNCTION artifact_access_bind() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM cases WHERE id = NEW.case_id AND scope = NEW.scope) THEN
        RAISE EXCEPTION 'artifact access: case % is not in scope %', NEW.case_id, NEW.scope
            USING ERRCODE = 'check_violation', CONSTRAINT = 'artifact_access_scope';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM case_artifacts WHERE case_id = NEW.source_case_id AND position = NEW.position
                   AND artifact_sha256 = NEW.artifact_sha256) THEN
        RAISE EXCEPTION 'artifact access: % is not original % of case %', NEW.artifact_sha256, NEW.position,
            NEW.source_case_id USING ERRCODE = 'check_violation', CONSTRAINT = 'artifact_access_artifact';
    END IF;
    IF NEW.via = 'inherited' AND NOT EXISTS (
            SELECT 1 FROM case_inherited_sources WHERE id = NEW.inherited_source_id AND case_id = NEW.case_id
            AND source_case_id = NEW.source_case_id AND position = NEW.position
            AND artifact_sha256 = NEW.artifact_sha256) THEN
        RAISE EXCEPTION 'artifact access: case % was not granted %', NEW.case_id, NEW.artifact_sha256
            USING ERRCODE = 'check_violation', CONSTRAINT = 'artifact_access_granted';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER artifact_access_bind BEFORE INSERT ON artifact_access
    FOR EACH ROW EXECUTE FUNCTION artifact_access_bind();
