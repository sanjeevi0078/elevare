"""
Elevare Security Package
JWT authentication, RBAC role guards, and multi-tenant isolation boundaries.
"""

from security.auth import (
    Principal,
    RoleLiteral,
    assert_tenant_access,
    get_current_principal,
    oauth2_scheme,
    require_role,
    scope_room_to_tenant,
    verify_ws_principal,
)

__all__ = [
    "Principal",
    "RoleLiteral",
    "oauth2_scheme",
    "get_current_principal",
    "require_role",
    "verify_ws_principal",
    "assert_tenant_access",
    "scope_room_to_tenant",
]
