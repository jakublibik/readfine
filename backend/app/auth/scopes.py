"""What an API token may do, and who may use MCP at all.

Code checks a single scope (`SCOPE_MCP_READ in token.scopes`); the settings page
offers token types, each a fixed set of scopes. `mcp:write` means the state of an
article: read and unread now, star and archive later. The type's label says so from
the start, because tokens already issued gain those too. Anything beyond an article's
state (labels, filters, folders) needs a scope of its own.
"""
from typing import Literal

SCOPE_API = "api"
SCOPE_MCP_READ = "mcp:read"
SCOPE_MCP_WRITE = "mcp:write"

TokenType = Literal["api", "mcp"]

TOKEN_TYPES: dict[str, tuple[str, ...]] = {
    "api": (SCOPE_API,),
    # No read-only type is offered, but the scopes stay apart, so one can be added.
    "mcp": (SCOPE_MCP_READ, SCOPE_MCP_WRITE),
}

TOKEN_TYPE_LABELS: dict[str, str] = {
    "api": "API",
    "mcp": "MCP",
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
