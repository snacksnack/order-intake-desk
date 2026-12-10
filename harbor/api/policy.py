"""Roles and capabilities (PRD section 4). The server checks a capability on every read and mutation.

Roles come from Okta groups at sign-in; one identity may hold several roles (separation of duties is not a v1
requirement). Capabilities are what endpoints ask for, so a role change is one edit here, not a hunt through routes.
"""

from enum import StrEnum

from harbor.settings import ROLES


class Capability(StrEnum):
    CASE_READ = "case.read"            # inbox, case detail, evidence
    INTAKE_CREATE = "intake.create"    # upload or paste an order
    CASE_RESUME = "case.resume"        # requeue a technical hold
    CASE_REVALIDATE = "case.revalidate"   # re-check the current revision against fresh ERP facts (RC1-759)
    CASE_CORRECT = "case.correct"      # record evidenced corrections as a new revision (RC1-746)
    CASE_APPROVE = "case.approve"      # approve the exact revision (RC1-747)
    CASE_REJECT = "case.reject"        # reject an unsubmitted case and release its PO (RC1-764)
    CASE_DECIDE = "case.decide"        # decide an amendment, a PO collision or a repeat on a link (RC1-761)
    SUBMISSION_RESUME = "submission.resume"   # continue a held submission's same intent (RC1-749)
    ADMIN_OPERATE = "admin.operate"    # pause dispatch, reset the demo (RC1-750)


ROLE_CAPABILITIES: dict[str, frozenset[Capability]] = {
    # Inspect permitted orders and evidence. Cannot edit, approve, reset, or invoke retries.
    "viewer": frozenset({Capability.CASE_READ}),
    # Upload, inspect, correct, resume a technical hold, reject an unsubmitted request (PRD section 4). Cannot
    # approve.
    "reviewer": frozenset({Capability.CASE_READ, Capability.INTAKE_CREATE, Capability.CASE_RESUME,
                           Capability.CASE_REVALIDATE, Capability.CASE_CORRECT, Capability.CASE_REJECT,
                           Capability.CASE_DECIDE}),
    # Review validation and approve the exact revision. Approval is not permission to edit. Revalidating is not an
    # edit: it refreshes facts inside the approval window without touching the draft.
    "approver": frozenset({Capability.CASE_READ, Capability.CASE_APPROVE, Capability.CASE_REVALIDATE}),
    # Operate the demo and inspect technical failures. Not an approver unless also granted that role. Only an
    # administrator resumes a held submission: it is a technical action on an approved intent, never an edit.
    "administrator": frozenset({Capability.CASE_READ, Capability.CASE_RESUME, Capability.SUBMISSION_RESUME,
                                Capability.ADMIN_OPERATE}),
}
if set(ROLE_CAPABILITIES) != set(ROLES):
    raise RuntimeError("every role needs a capability set")


def roles_from_groups(groups: object, mapping: dict[str, str]) -> frozenset[str]:
    """Map the ID token's groups claim to roles. Anything that is not a list of strings maps to no roles."""
    if not isinstance(groups, list) or not all(isinstance(g, str) for g in groups):
        return frozenset()
    held = set(groups)
    return frozenset(role for role, group in mapping.items() if group in held)


def capabilities(roles: frozenset[str]) -> frozenset[Capability]:
    caps: set[Capability] = set()
    for role in roles:
        caps |= ROLE_CAPABILITIES.get(role, frozenset())
    return frozenset(caps)
