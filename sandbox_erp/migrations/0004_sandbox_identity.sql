-- RC1-774 (ADR 0031 section 1): this sandbox's identity, one row, created with the database and never changed. It
-- lives in the database, so a restore keeps it and a different database never shares it. Harbor records it at bind
-- and refuses to send its reset credential to a sandbox that reports another id.

CREATE TABLE sandbox_identity (
    singleton  boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    sandbox_id uuid NOT NULL DEFAULT gen_random_uuid(),
    created_at timestamptz NOT NULL DEFAULT now()
);
INSERT INTO sandbox_identity DEFAULT VALUES;

CREATE FUNCTION sandbox_identity_fixed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'the sandbox identity is set once, when the database is created'
        USING ERRCODE = 'check_violation', CONSTRAINT = 'sandbox_identity_fixed';
END $$;
CREATE TRIGGER sandbox_identity_fixed BEFORE INSERT OR UPDATE OR DELETE ON sandbox_identity
    FOR EACH ROW EXECUTE FUNCTION sandbox_identity_fixed();
CREATE TRIGGER sandbox_identity_no_truncate BEFORE TRUNCATE ON sandbox_identity
    FOR EACH STATEMENT EXECUTE FUNCTION sandbox_identity_fixed();
