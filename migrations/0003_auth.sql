-- RC1-758: distributor scope on cases, and server-side sign-in sessions.

-- Every case belongs to one distributor scope. Existing rows are Harbor's; new rows must name their scope.
ALTER TABLE cases ADD COLUMN scope text NOT NULL DEFAULT 'harbor';
ALTER TABLE cases ALTER COLUMN scope DROP DEFAULT;
CREATE INDEX cases_scope_received ON cases (scope, received_at);

-- One row per sign-in. The cookie holds a random token; only its SHA-256 is stored, so reading this table does not
-- yield a usable cookie. Roles are fixed at sign-in: an Okta group change applies at the next sign-in, and
-- session_hours bounds how long an old grant can last.
CREATE TABLE sessions (
    token_sha256  char(64) PRIMARY KEY CHECK (token_sha256 ~ '^[0-9a-f]{64}$'),
    issuer        text NOT NULL,
    subject       text NOT NULL,
    email         text,
    name          text,
    roles         text[] NOT NULL CHECK (cardinality(roles) > 0),
    scope         text NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT now(),
    expires_at    timestamptz NOT NULL,
    ended_at      timestamptz,
    CHECK (expires_at > created_at)
);
CREATE INDEX sessions_subject ON sessions (subject);
