"""The write tools: marking listed articles read or unread, nothing else.

They need the mcp:write scope and act only on ids the caller names. The service
functions behind them are quiet on purpose: no story closed or reopened, no interest
signal, nothing that costs AI credit.
"""
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from app.mcp.context import logged_tool, mcp_session, require_write
from app.mcp.schemas import MarkResult
from app.services import article as article_service

MAX_IDS = 100

ArticleIds = Annotated[
    # Bounded to what the id column holds: a larger number is a bad argument, not a
    # database error.
    list[Annotated[int, Field(ge=1, le=2**63 - 1)]],
    Field(min_length=1, max_length=MAX_IDS,
          description=f"Article ids from list_articles, at most {MAX_IDS} per call."),
]

WRITE = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True,
         "openWorldHint": False}

MARK_READ = """\
Mark the listed articles read. Only these articles: other sources of the same story
(story_id) stay unread unless their ids are listed too. It does not count as the reader
having read them, so it does not affect their interest profile. Undo with mark_unread."""

MARK_UNREAD = """\
Mark the listed articles unread. Only these articles: other sources of the same story
stay as they are. Articles that already are unread do not change."""


async def mark_read(article_ids: ArticleIds) -> MarkResult:
    p = require_write()
    async with mcp_session() as session:
        return MarkResult(changed_ids=await article_service.mark_ids_read_quietly(
            p.user_id, article_ids, session))


async def mark_unread(article_ids: ArticleIds) -> MarkResult:
    p = require_write()
    async with mcp_session() as session:
        return MarkResult(changed_ids=await article_service.mark_ids_unread_quietly(
            p.user_id, article_ids, session))


def register_write_tools(server: MCPServer) -> None:
    for fn, description in ((mark_read, MARK_READ), (mark_unread, MARK_UNREAD)):
        server.tool(name=fn.__name__, description=description,
                    annotations=WRITE)(logged_tool(fn))
