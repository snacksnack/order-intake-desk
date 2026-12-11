# 30. Pausing submission dispatch

Status: Accepted (RC1-772; accepted by Reid 2026-12-11). Implemented in PR #46.

## Context
PRD NF-07: an administrator can pause dispatch of new submissions while intake and review remain available. Pausing
never changes an already-dispatched outcome, reconciliation of uncertain writes stays available under controlled
retry budgets, and resume processes committed intents without regenerating payloads. AT-31: pause dispatch while an
earlier request is in flight; no new sends; uncertain prior work remains reconcilable. AP-06 lists administrative
pause among the audited events.

ADR 0028 stays reserved for RC1-777 (conflict resolution), which follows this story; RC1-774 (reset) follows 777.
Nothing here changes the conflict guards or their handling.

What the code showed before building:
- **Every POST authorization is one statement**: the `INSERT INTO submission_attempts` in
  `submit_worker._start_attempt`. The attempt row commits before any byte is sent (ADR 0020), so "authorized" has a
  precise meaning. The paths that reach it, each holding the job row (fence), the intent row, the case row and the
  identity key, in that order:

  | Path | Route to the insert | Transaction |
  |---|---|---|
  | First attempt | claim, `begin` with the intent `pending` | begin's |
  | Same-key retry, every attempt proven not created (e.g. THROTTLED) | `begin`, not uncertain, dispatches < 8 | begin's |
  | Retry after a lookup that decided nothing | `after_lookup` | after_lookup's |
  | Final lookup's fall-through | `after_lookup` when dispatches < 8 (at 8 it exhausts) | after_lookup's |
  | Claim after lease expiry | `claim()` only fences and takes the job; one of the rows above authorizes | none at claim |
  | Manual submission resume (ADR 0021) | reschedules the job; one of the rows above authorizes | none |

  `ErpAdapter.create_order` and `send_order` called directly are not an application path: only the sandbox contract
  tests do it, and they write no attempt row.
- **The paths that hold a job or schedule a retry** (`_schedule`, `_exhaust`, `_decide`, `_hold_before_dispatch`,
  `finish` on CONFLICT/INVALID, a terminal intent at begin, approval queueing the job, the per-intent resume) need no
  change: none of them authorizes a POST.
- **Cases and sessions are bound to one distributor scope** (`settings.scope`).

## Decision

### 1. The boundary
Once a pause has committed, no new POST is authorized in its scope, same-key retries included. The check runs in the
transaction that would authorize the dispatch, under the lock below, after every existing pre-dispatch hold (hash
mismatch, open conflict). **A request authorized before the pause committed may still reach the ERP afterward.** The
promise is "no new authorization", never "no network send", and nothing here describes the pause as stopping
requests already on their way.

### 2. Where the state lives: append-only events, no state row
`dispatch_control_events` (migration 0017) is the only record. A scope's state is its latest event. The database keeps
each scope's chain linear and alternating:
- `UNIQUE (scope, seq)`: one root (seq 1) per scope, and each position is taken once, so an insert that names a stale
  predecessor collides with the head that replaced it;
- `(scope, follows, follows_seq)` references `(scope, id, seq)`, with `follows_seq = seq - 1`: the predecessor is in
  the same scope and immediately before;
- `(action = 'pause') = (seq odd)`: pause, resume, pause, and so on;
- UPDATE, DELETE and TRUNCATE are refused while the triggers are enabled (`refuse_change`, `refuse_truncate`).

`dispatch_pause_holds` records, in the withholding transaction, each claim the pause stopped: job, fencing token,
budget window, intent, case, scope, the pause event, and what happened (`parked`, `lookup_scheduled`, `exhausted`).
A trigger refuses a hold that names a resume event or does not match its job's intent, case and scope.

### 3. Scope: per distributor scope
A pause applies to the scope of the administrator who records it, because that is the boundary every case, session and
capability check already uses. With one scope per deployment today it acts as a deployment-wide switch; another
scope's dispatch is unaffected (tested).

### 4. The race: an advisory lock, last in the authorizer's order
Authorizing takes `pg_advisory_xact_lock_shared(7720001, hashtext(scope))` after the identity key and reads the latest
event. Pause and resume take the same key exclusively, and take no job, intent or case lock. The authorizer's order is
job, intent, case, identity, control; pause and resume hold only the control key, so they add no edge to that order.
That is the whole claim: it is tested (a pause and a resume complete under a lock timeout while another transaction
holds the case's job, intent and case rows, and the pausing backend holds no lock on those tables), not a general
statement that deadlocks are impossible.

"After the pause takes effect" means after its commit:
- an authorization holding the shared key commits its attempt before the pause can commit (the pause waits);
- an authorization that asks for the key after the pause committed reads that pause (READ COMMITTED: each statement
  sees every earlier commit), writes no attempt row and sends nothing.

### 5. What a claim that would POST does while paused
Saved evidence decides first, as always: `begin` reads the verdict before any budget, window or pause.
- **No uncertain send** (intent pending, or every attempt proven not created): the job is **parked**, state `held`,
  hold reason `DISPATCH_PAUSED`. The intent and the case keep their states (`approved`, `submitting` or
  `outcome_unknown`); the case is not put on `submission_hold`, which means "an operator must look at this case".
  The per-intent resume refuses a parked job (`409 DISPATCH_PAUSED`); only resuming dispatch releases it.
- **An uncertain send** (an attempt without an answer, or an UNKNOWN one): reconciliation continues. The lookup that
  found nothing does not fall through to a POST; the job is scheduled (`retry_scheduled`,
  `DISPATCH_PAUSED_LOOKUP_ONLY`) for another lookup-only claim at the backoff for the lookups already made (5 s, 10 s,
  ... 300 s, never under 5 s), and never before a destination wait still on the job. Within the existing lookup
  budget and window; when either runs out the job exhausts exactly as it would unpaused (`SUBMISSION_BUDGET_EXHAUSTED`,
  remote outcome kept), and the case event names the pause. A later lookup that finds the verified order confirms the
  case without resuming dispatch and without another POST.

### 6. Resume
Resume writes one event and touches no job, so it takes no job lock. A parked job becomes claimable again once its
scope is not paused, and only under its own restrictions: `not_before` due, `remote_not_before` passed, no unresolved
destination wait. No other hold is claimable. A lookup-only job carries on with its schedule and POSTs at its next
miss. Resume never regenerates a payload, never mints a key, and resets no budget, window or destination wait.

**Paused time counts against the 30-minute window** (SU-08 bounds automatic dispatch to 30 minutes, and a pause does
not stretch it). A parked job whose window has passed exhausts at its first claim after resume and then needs the
per-intent resume (ADR 0021), which is the explicit, audited action that opens a new window. The operator sees this
coming: the state read and the resume response report `parked_jobs` and `parked_window_over`.

### 7. The lost-worker count
A pending intent is held `WORKER_LOST_BEFORE_DISPATCH` after more than three claims in a window that reached no
attempt. Claims that a pause parked are not lost workers: the count excludes earlier claims **of the same window**
whose park committed (a `parked` hold row with that window and a lower fencing token). A claim that died before its
hold committed left no row and still counts; parks from an earlier window never excuse claims in a later one. The
counter itself is not changed.

### 8. Requests
`POST /api/admin/dispatch/pause` and `/resume` need `admin.operate`; `GET /api/admin/dispatch` needs `case.read` and
answers for the caller's scope only. Each write records actor, trimmed reason (3-500 characters), time and the server
request ID. `client_request_id` (8-200 characters, unique per actor) names one request: its scope, action and trimmed
reason. An exact retry returns the original event with `200 replayed`, even if the state has changed since; the same id
with any other scope, action or reason is `409 REQUEST_ID_REUSED`. A pause while paused is `409 ALREADY_PAUSED`; a
resume while not paused is `409 NOT_PAUSED`; neither writes anything.

### 9. The timeline
Pause and resume are scope events, not case events. A case's timeline (ADR 0029) shows them where they touched the
case: each `dispatch_pause_holds` row of the case (`submission.dispatch_withheld`, actor `service:submit`), the pause
event it names (`dispatch.paused`: actor, reason, request ID) and the resume that ended that pause
(`dispatch.resumed`). A case that no pause held shows neither. Both tables are in `READ_TABLES`, so the catalog and
TRUNCATE tests cover them.

## Tests (tests/integration/test_dispatch_pause.py, tests/test_retry_policy.py)
- AT-31: a request authorized before the pause reaches the ERP after it (allowed; the test proves it is allowed, not
  when its bytes travelled); while paused the uncertain work is looked up, not re-sent; after resume it confirms.
- A worker paused right after its claim authorizes nothing and sends nothing; the destination received nothing.
- The race, both ways: an authorization holding the shared key wins and the pause waits for it; a pause holding the
  exclusive key wins and the blocked authorization leaves no attempt row.
- An uncertain lookup that would POST holds while paused, then proceeds after resume with the same key and bytes, in
  the same window, with no new budget.
- A first lookup misses, a later one finds the verified order: submitted while still paused, one POST in total.
- Paused lookups spend the existing lookup budget, then exhaust without a POST.
- After resume, a parked job still waits for `remote_not_before`, `not_before` and an unresolved wait; an unrelated
  hold is not revived. Paused time counts against the window, and the state read says so.
- Repeated pause and resume cycles are not lost workers; a crash (SIGKILL) inside the withholding transaction still
  counts; parks from an earlier window excuse nothing after a per-intent resume.
- A new process sees the pause. Only `admin.operate` pauses or resumes; another scope's pause does not stop this one.
- Reasons and request ids; double pause and double resume; exact retries after the state changed; reuse with another
  scope, action or reason; concurrent identical and concurrent first pauses.
- The chain: concurrent first roots, a stale predecessor, another scope's predecessor, a gap, a repeat action, a root
  with a predecessor. Rows refuse UPDATE and DELETE; holds must name a pause and their own job.
- The timeline entries, and their absence on a case the pause never held.
- Pause and resume take no job, intent or case lock.
- The lookup-only schedule (pure): backoff, budget, window, destination wait.

## Consequences
- An administrator can stop new POSTs in one call, with a recorded reason, and the guard holds at the only statement
  that authorizes one. It does not recall a request already authorized, and nothing describes it as doing so.
- Reconciliation keeps running while paused, so a pause does not leave uncertain orders unresolved, but it spends the
  same lookup budget and window it always would.
- A long pause exhausts parked intents; each then needs a per-intent resume. That is deliberate (the 30-minute bound
  stays a bound) and visible before resume.
- The audit is application-enforced: the runtime role owns these tables and can disable the triggers (RC1-778). The
  timeline does not show every retry scheduling event (RC1-779), so it is not a complete audit log.
- Revisit if a deployment hosts several scopes and needs a deployment-wide stop: that would be a second key above the
  scope key, taken in the same position.
