"""Admin authorisation matrix (AC-6, SECURITY section 4). Pure: no I/O.

Roles: ``operator`` (platform-wide), ``tenant_admin`` and ``viewer`` (one tenant each). Every
admin endpoint names exactly one :class:`Permission`; :func:`authorize` is the only decision
point. Anything not granted here is denied.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from nexus.tiers import PrivacyTier, max_tier


class Role(StrEnum):
    OPERATOR = "operator"
    TENANT_ADMIN = "tenant_admin"
    VIEWER = "viewer"


class ActorKind(StrEnum):
    STATIC = "static"  # NEXUS_ADMIN_TOKEN, break-glass operator
    BOOTSTRAP = "bootstrap"  # single-use development token
    CREDENTIAL = "credential"  # an admin_credential row


class Permission(StrEnum):
    # Platform (operator only; never tenant-scoped)
    TENANT_CREATE = "tenant.create"
    TENANT_LIST = "tenant.list"
    PLATFORM_READ = "platform.read"  # configuration view, global audit, chain verification
    DEPLOYMENT_WRITE = "deployment.write"  # global deployment capacity and enablement
    EVALUATION_READ = "evaluation.read"  # registered offline evaluation runs (M7)
    EVALUATION_WRITE = "evaluation.write"  # register a run
    # Tenant-scoped, operator only: lifecycle and the money/capacity envelope of the tenant
    TENANT_LIFECYCLE = "tenant.lifecycle"
    TENANT_ENVELOPE = "tenant.envelope"  # tenant budget, tenant limits, strict mode, retention
    TENANT_POLICY_RELAX = "tenant.policy.relax"  # lower the floor, widen regions
    # Tenant-scoped, tenant_admin and operator
    TENANT_POLICY_TIGHTEN = "tenant.policy.tighten"  # raise the floor, narrow regions, models
    PROJECT_WRITE = "project.write"
    KEY_WRITE = "key.write"  # create, revoke, rotate, key limits
    SCOPED_BUDGET_WRITE = "budget.scoped.write"  # project and key budgets
    ROUTE_WRITE = "route.write"
    CREDENTIAL_WRITE = "credential.write"
    CREDENTIAL_READ = "credential.read"
    # Tenant-scoped, every role
    TENANT_READ = "tenant.read"
    PROJECT_READ = "project.read"
    KEY_READ = "key.read"
    BUDGET_READ = "budget.read"
    ROUTE_READ = "route.read"
    DECISION_READ = "decision.read"
    USAGE_READ = "usage.read"
    AUDIT_READ = "audit.read"


PLATFORM_PERMISSIONS = frozenset(
    {
        Permission.TENANT_CREATE,
        Permission.TENANT_LIST,
        Permission.PLATFORM_READ,
        Permission.DEPLOYMENT_WRITE,
        Permission.EVALUATION_READ,
        Permission.EVALUATION_WRITE,
    }
)
_READ = frozenset(
    {
        Permission.TENANT_READ,
        Permission.PROJECT_READ,
        Permission.KEY_READ,
        Permission.BUDGET_READ,
        Permission.ROUTE_READ,
        Permission.DECISION_READ,
        Permission.USAGE_READ,
        Permission.AUDIT_READ,
    }
)
_TENANT_ADMIN = _READ | {
    Permission.TENANT_POLICY_TIGHTEN,
    Permission.PROJECT_WRITE,
    Permission.KEY_WRITE,
    Permission.SCOPED_BUDGET_WRITE,
    Permission.ROUTE_WRITE,
    Permission.CREDENTIAL_WRITE,
    Permission.CREDENTIAL_READ,
}
GRANTS: dict[Role, frozenset[Permission]] = {
    Role.OPERATOR: frozenset(Permission),
    Role.TENANT_ADMIN: frozenset(_TENANT_ADMIN),
    Role.VIEWER: _READ,
}

MAX_CREDENTIAL_DAYS = 90


@dataclass(frozen=True)
class Actor:
    kind: ActorKind
    role: Role
    tenant_id: uuid.UUID | None  # None only for operators
    credential_id: uuid.UUID | None = None
    expires_at: datetime | None = None  # None: static/bootstrap token

    def __post_init__(self) -> None:
        if (self.role is Role.OPERATOR) != (self.tenant_id is None):
            msg = "operators have no tenant; tenant roles have exactly one"
            raise ValueError(msg)


def authorize(actor: Actor, permission: Permission, tenant_id: uuid.UUID | None) -> bool:
    """True iff ``actor`` may exercise ``permission`` on ``tenant_id`` (None = platform)."""
    if permission not in GRANTS[actor.role]:
        return False
    if actor.role is Role.OPERATOR:
        return True
    if permission in PLATFORM_PERMISSIONS or tenant_id is None:
        return False
    return actor.tenant_id == tenant_id


def may_mint(actor: Actor, role: Role, tenant_id: uuid.UUID | None, expires_at: datetime) -> bool:
    """Whether ``actor`` may create a credential: never above its own role or tenant, and a
    tenant admin's credentials never outlive its own."""
    if not authorize(actor, Permission.CREDENTIAL_WRITE, tenant_id):
        return False
    if actor.role is Role.OPERATOR:
        return (role is Role.OPERATOR) == (tenant_id is None)
    if role is Role.OPERATOR or tenant_id != actor.tenant_id:
        return False
    return actor.expires_at is None or expires_at <= actor.expires_at


def policy_change_permission(
    *,
    current_floor: PrivacyTier,
    new_floor: PrivacyTier | None,
    current_regions: tuple[str, ...],
    new_regions: tuple[str, ...] | None,
) -> Permission:
    """A floor that does not rise or a region set that is not a narrowing relaxes the tenant's
    privacy/residency envelope and needs the operator (TN-2, TN-6: tenants only tighten).

    Regions: an empty set means "unrestricted", so any non-empty set narrows an empty one, and
    a non-empty set narrows another only if it is a subset; clearing them relaxes.
    """
    relax = False
    if new_floor is not None and max_tier(new_floor, current_floor) != new_floor:
        relax = True
    if new_regions is not None and current_regions:
        # Clearing a restriction, or adding a region outside it, widens residency.
        relax = relax or not new_regions or not set(new_regions) <= set(current_regions)
    return Permission.TENANT_POLICY_RELAX if relax else Permission.TENANT_POLICY_TIGHTEN


def allow_list_change_permission(current: tuple[str, ...], new: tuple[str, ...]) -> Permission:
    """The tenant model allow-list (ADR-013): empty means unrestricted. Restricting an
    unrestricted tenant, or shrinking a list, tightens; clearing it or adding a model relaxes."""
    if not current:
        return Permission.TENANT_POLICY_TIGHTEN if new else Permission.TENANT_POLICY_RELAX
    if new and set(new) <= set(current):
        return Permission.TENANT_POLICY_TIGHTEN
    return Permission.TENANT_POLICY_RELAX
