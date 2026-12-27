"""Who an MCP request acts for, and the tool plumbing around it.

The endpoint sets the principal for one request; tools read it. The user always
comes from the token, never from a tool argument.
"""
import functools
import logging
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import AsyncIterator

from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

import app.database as db
from app.auth.scopes import SCOPE_MCP_WRITE

logger = logging.getLogger("app.mcp")

# The longest one statement of a tool may run. Ranking a search for a common word reads
# every match, and a client that gave up waiting does not stop the query it started.
STATEMENT_TIMEOUT_MS = 10_000
_QUERY_CANCELED = "57014"


@dataclass(frozen=True)
class McpPrincipal:
    user_id: int
    role: str
    token_id: int
    scopes: frozenset[str]


current_principal: ContextVar[McpPrincipal | None] = ContextVar(
    "mcp_current_principal", default=None)


def principal() -> McpPrincipal:
    p = current_principal.get()
    if p is None:  # the endpoint never hands a request to the SDK without one
        raise RuntimeError("MCP tool called without an authenticated principal")
    return p


def require_write() -> McpPrincipal:
    """For a tool that changes data. The endpoint does not know which tool a
    request calls, so the write scope is checked here, as a tool error."""
    p = principal()
    if SCOPE_MCP_WRITE not in p.scopes:
        raise ToolError("This token is read-only. Create a new MCP token in "
                        "Readfine's settings to use this tool.")
    return p


@asynccontextmanager
async def mcp_session() -> AsyncIterator[AsyncSession]:
    """A session of its own for each tool call, rolled back if the call fails. The
    time limit lasts until the transaction ends, so it never reaches the pool."""
    async with db.async_session_factory() as session:
        try:
            await session.execute(
                text(f"SET LOCAL statement_timeout = {int(STATEMENT_TIMEOUT_MS)}"))
            yield session
        except BaseException:
            await session.rollback()
            raise


def logged_tool(fn):
    """Wrap a tool: one log line per call, and no internals in a failure.

    Logs the tool, the user, the duration and the outcome; never the arguments or
    what came back, which are the user's reading. A ToolError is a failure the tool
    saw coming and its message goes to the client. Anything else becomes "internal
    error": the SDK would otherwise log it with a traceback, and an SQLAlchemy error
    carries the SQL and its parameters.
    """
    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        p = current_principal.get()
        user_id = p.user_id if p else None
        start = time.monotonic()
        try:
            result = await fn(*args, **kwargs)
        except ToolError:
            logger.info("mcp tool=%s user_id=%s ms=%d outcome=refused",
                        fn.__name__, user_id, (time.monotonic() - start) * 1000)
            raise
        except Exception as exc:
            if isinstance(exc, DBAPIError) and db.sqlstate(exc) == _QUERY_CANCELED:
                logger.warning("mcp tool=%s user_id=%s ms=%d outcome=timeout",
                               fn.__name__, user_id, (time.monotonic() - start) * 1000)
                raise ToolError(
                    "This took too long and was stopped. Ask for less: one feed or folder, "
                    "a shorter period, a rarer search word, or sort=\"newest\" for a "
                    "search.") from None
            logger.error("mcp tool=%s user_id=%s ms=%d outcome=error exc=%s",
                         fn.__name__, user_id, (time.monotonic() - start) * 1000,
                         type(exc).__name__)
            raise ToolError("Internal error") from None
        logger.info("mcp tool=%s user_id=%s ms=%d outcome=ok",
                    fn.__name__, user_id, (time.monotonic() - start) * 1000)
        return result
    return wrapper
