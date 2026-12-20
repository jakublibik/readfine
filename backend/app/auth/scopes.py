"""What an API token may do, and who may use MCP at all.

Code checks a single scope (`SCOPE_MCP_READ in token.scopes`); the settings page
offers token types, each a fixed set of scopes. `mcp:write` means the phase-1 writes
(marking articles read and unread) for good: a later write ability gets a scope of
its own, so tokens already issued do not gain it.
"""
from typing import Literal

SCOPE_API = "api"
SCOPE_MCP_READ = "mcp:read"
SCOPE_MCP_WRITE = "mcp:write"

TokenType = Literal["api", "mcp_read", "mcp_write"]

TOKEN_TYPES: dict[str, tuple[str, ...]] = {
    "api": (SCOPE_API,),
    "mcp_read": (SCOPE_MCP_READ,),
    "mcp_write": (SCOPE_MCP_READ, SCOPE_MCP_WRITE),
}

TOKEN_TYPE_LABELS: dict[str, str] = {
    "api": "API",
    "mcp_read": "MCP, read only",
    "mcp_write": "MCP, read and mark read",
}

MCP_ACCESS_VALUES = ("off", "admins", "all")


def token_type_of(scopes: list[str] | tuple[str, ...]) -> str | None:
    """The type a set of scopes was issued as, or None for a set no type gives."""
    wanted = set(scopes)
    for name, type_scopes in TOKEN_TYPES.items():
        if set(type_scopes) == wanted:
            return name
    return None


def is_mcp_type(token_type: str) -> bool:
    return SCOPE_API not in TOKEN_TYPES.get(token_type, (SCOPE_API,))


def mcp_allowed_for(mcp_access: str, role: str) -> bool:
    """Whether a user with this role may use (and create tokens for) MCP."""
    if mcp_access == "all":
        return True
    if mcp_access == "admins":
        return role == "admin"
    return False
