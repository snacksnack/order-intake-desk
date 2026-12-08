# 2. Okta OIDC for reviewers and approvers

Status: Accepted (Reid, 2026-12-08, RC1-738 decision log).

## Decision
Authenticate with Okta OIDC (authorization code + PKCE). Okta groups map to the PRD's capabilities: reviewer,
approver, administrator, viewer. Reuse the ESP Migration Agent and Program Copilot pattern. Every approval records
the Okta subject. Capabilities are enforced on the server for every read and mutation (PRD section 4).

## Consequences
- One demo identity may hold reviewer and approver; separation of duties is not a v1 requirement.
- Unauthenticated visitors get a curated read-only tour, never administrative controls.
