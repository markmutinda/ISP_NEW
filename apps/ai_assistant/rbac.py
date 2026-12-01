"""
RBAC for the assistant. Reuses ``HasRoleAccessPolicy`` itself (same code path as
the dashboard APIs) by presenting it with a tiny stub request/view, so the
assistant can never be more permissive than the dashboard.
"""
from __future__ import annotations

from types import SimpleNamespace

from apps.core.permissions import HasRoleAccessPolicy

# Roles that may use the assistant. 'customer' is never allowed.
ALLOWED_ROLES = ("admin", "staff", "accountant", "support", "technician")


def role_allowed(user) -> bool:
    if not user or not getattr(user, "is_authenticated", False):
        return False
    return str(getattr(user, "role", "") or "").lower() in ALLOWED_ROLES


def has_rbac(user, path: str, action: str = "view") -> bool:
    """True when ``user`` may perform ``action`` on dashboard ``path``."""
    if not role_allowed(user):
        return False
    request = SimpleNamespace(user=user, method="GET", path="")
    view = SimpleNamespace(required_rbac_path=path, action=None)
    perm = HasRoleAccessPolicy()
    perm._required_action = lambda _request, _view: action  # pin the action token
    try:
        return bool(perm.has_permission(request, view))
    except Exception:
        return False  # fail closed
