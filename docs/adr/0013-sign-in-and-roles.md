# 13. Sign-in sessions, roles and server-side checks

Status: Accepted (RC1-758, 2026-12-09; PR #10, merged b577fd2; live Okta sign-in passed, PR #11 merged 50a38ce). Split from RC1-747, which keeps the approval transaction.

## Context
ADR 0002 chose Okta OIDC with groups mapped to the PRD's four capabilities. Until now the API ran on a dev-local
placeholder (RC1-741): loopback requests acted as one user with every right. PRD section 4 and NF-04 require every
read and mutation to check a capability on the server, and AT-18/AT-30 require that a refused call, a guessed case
ID or a forged role changes nothing.

## Decision
1. **Authorization code + PKCE through Authlib**, the ESP Migration Agent's library and settings: a confidential
   client (client secret) that also sends PKCE S256, with state and nonce. The in-flight sign-in (state, nonce,
   verifier) is a signed cookie scoped to `/auth`, 10 minutes, HttpOnly, SameSite=Lax, Secure on https. Each
   attempt starts clean, and the callback clears it whether it succeeds or fails.
2. **ID-token checks** are Authlib's (JWKS signature, `aud`, `exp`/`iat` with 60 s leeway, nonce, the RS256 list
   from discovery) plus two rules of ours. The issuer is pinned to `HARBOR_OIDC_ISSUER`. Passing any claim
   options turns off Authlib's own issuer default, so the pin carries the issuer check by itself, and a test
   removes it to show that. A token response without an ID token is refused, because Authlib validates only the
   ID tokens it is given.
3. **Groups map to roles, roles to capabilities.** `HARBOR_OKTA_GROUP_<ROLE>` names one group per role (defaults
   `harbor-viewer`, `harbor-reviewer`, `harbor-approver`, `harbor-administrator`). Matching is on exact names, and
   a claim that is not a list of strings maps to nothing. No mapped group means no session (403). Capabilities
   live in one table (`harbor/api/policy.py`), and endpoints ask for a capability, never a role. One identity may
   hold several roles.
4. **Server-side sessions in Postgres.** The cookie is 256 random bits; the table stores only its SHA-256. A
   session records issuer, subject, email, name, roles and scope, and lasts `HARBOR_SESSION_HOURS` (8). Sign-out
   ends it on the server, so a copied cookie stops working. Roles are fixed at sign-in, so a group change in Okta
   applies at the next sign-in, at most 8 hours later. The audit identity is `okta:<sub>`, never email.
5. **Distributor scope.** Every case carries `scope` (migration 0003; existing rows are `harbor`). Reads and
   resumes filter by the caller's scope, so a case outside it answers 404, the same as one that does not exist.
6. **Cross-site writes.** Every POST/PUT/PATCH/DELETE passes the Program Copilot rule (ADR 003 there). An `Origin`
   header must equal the public origin exactly. Without one, `Sec-Fetch-Site` must be `same-origin` or `none`.
   With neither, the request is refused. dev-local gets the same check, because any page open in the developer's
   browser can reach loopback.
7. **Fail closed at startup.** `okta` mode refuses to start without issuer, client ID, client secret, an https
   issuer, an https public origin (http only for localhost), a session secret of at least 32 characters, and
   distinct group names. dev-local refuses to start on Fly. Any other mode answers 401 to every API call.

## Consequences
- The dev-local user now holds `HARBOR_DEV_ROLES` (default `reviewer`), not every right.
- Okta sign-out is local: the Okta session itself is not ended. Revoking access in Okta takes effect at the next
  sign-in or at session expiry. RC1-747 decides whether approval re-confirms the identity with Okta first
  (the ESP refresh-token pattern).
- Unauthenticated visitors get 401s. The curated read-only tour (PRD section 4) arrives with the UI in
  RC1-756/757.
- No audit table exists yet (AP-06). Sessions record who signed in and when. Approval evidence comes in RC1-747.

## Verification
- `tests/test_auth_policy.py`: the role and capability table, group mapping, the startup refusals and the
  cross-site matrix.
- `tests/integration/test_auth.py`: runs the full flow through Authlib against a mock Okta (`httpx2.MockTransport`)
  that signs real RS256 tokens and checks PKCE and client authentication at its token endpoint. It covers the
  ID-token rejection matrix (issuer, audience, expiry, nonce, missing `sub`, wrong key, HS256, `alg: none`, no ID
  token, an issuer pinned against hostile discovery), forged state, code replay, an unreachable IdP, every role
  against every endpoint with row counts proving no side effects, sign-out, cookie replay, expiry, cross-site
  writes and cross-scope reads.
- Mutation check: removing the issuer pin, the ID-token check, the cross-site guard or the sign-out filter each
  fails its test.
- **Live Okta tenant: PASSED 2026-12-09.** The owner created the app and the four groups in the Okta admin console
  and signed in locally (`http://localhost:8001`). `/api/me` returned the Okta subject, `via: okta`, scope `harbor`,
  all four roles and their five capabilities. Three setup mistakes were each refused rather than worked around: an
  issuer set to the `-admin` console host failed the issuer pin, a callback reopened after a restart failed the
  state check, and a groups filter of *Starts with* `^harbor-.*` produced no groups claim, so no session. The server
  log named each cause, which led to the sign-in failure logging added during the check. The README steps now
  carry these fixes.
