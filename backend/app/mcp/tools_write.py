"""The write tools: the read, star and archive state of listed articles, nothing else.

They need the mcp:write scope and act only on ids the caller names. The service
functions behind them are quiet on purpose: no story closed or reopened, no interest
signal, nothing that costs AI credit.
"""
from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from app.mcp.context import logged_tool, mcp_session, require_write
from app.mcp.schemas import MarkResult, ReleaseResult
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
# An article no longer kept is deleted in time, like any other old one.
RELEASE = {**WRITE, "destructiveHint": True}

# In the description as well as in the result's schema: clients such as Claude Code show
# the model only the description.
RESULT = """
Returns changed_ids, and not_found_ids for ids that are not an article the reader has.
An id in no list already was in that state."""

MARK_READ = """\
Mark the listed articles read. Only these articles: other sources of the same story
(story_id) stay unread unless their ids are listed too. It does not count as the reader
having read them, so it does not affect their interest profile. Undo with mark_unread."""

MARK_UNREAD = """\
Mark the listed articles unread. Only these articles: other sources of the same story
stay as they are. Articles that already are unread do not change."""

STAR = """\
Star the listed articles. A starred article is kept for good and listed under Starred.
It does not count as the reader's own interest, so it does not affect their interest
profile, and by itself it starts no AI summary. Undo with unstar."""

UNSTAR = """\
Take the star off the listed articles. Without it an old article may be deleted. An
article the reader would lose access to right away stays starred and comes back in
refused_ids."""

ARCHIVE = """\
Archive the listed articles. An archived article is kept for good and listed under
Archived. It does not mark it read. Undo with unarchive."""

UNARCHIVE = """\
Take the listed articles out of the archive. Without it an old article may be deleted.
An article the reader would lose access to right away stays archived and comes back in
refused_ids."""


async def _write(article_ids: list[int], write) -> tuple[Any, list[int]]:
    """Run a service write; returns what it did and the ids the reader doesn't have."""
    p = require_write()
    async with mcp_session() as session:
        missing = await article_service.missing_ids(p.user_id, article_ids, session)
        return await write(p.user_id, article_ids, session), missing


async def mark_read(article_ids: ArticleIds) -> MarkResult:
    changed, missing = await _write(article_ids, article_service.mark_ids_read_quietly)
    return MarkResult(changed_ids=changed, not_found_ids=missing)


async def mark_unread(article_ids: ArticleIds) -> MarkResult:
    changed, missing = await _write(article_ids, article_service.mark_ids_unread_quietly)
    return MarkResult(changed_ids=changed, not_found_ids=missing)


async def _keep(article_ids: list[int], field: str) -> MarkResult:
    changed, missing = await _write(
        article_ids, lambda uid, ids, db: article_service.keep_ids_quietly(uid, ids, field, db))
    return MarkResult(changed_ids=changed, not_found_ids=missing)


async def _release(article_ids: list[int], field: str) -> ReleaseResult:
    (changed, refused), missing = await _write(
        article_ids, lambda uid, ids, db: article_service.release_ids_quietly(uid, ids, field, db))
    return ReleaseResult(changed_ids=changed, refused_ids=refused, not_found_ids=missing)


async def star(article_ids: ArticleIds) -> MarkResult:
    return await _keep(article_ids, "is_starred")


async def unstar(article_ids: ArticleIds) -> ReleaseResult:
    return await _release(article_ids, "is_starred")


async def archive(article_ids: ArticleIds) -> MarkResult:
    return await _keep(article_ids, "is_archived")


async def unarchive(article_ids: ArticleIds) -> ReleaseResult:
    return await _release(article_ids, "is_archived")


def register_write_tools(server: MCPServer) -> None:
    for fn, description, annotations in (
        (mark_read, MARK_READ, WRITE), (mark_unread, MARK_UNREAD, WRITE),
        (star, STAR, WRITE), (unstar, UNSTAR, RELEASE),
        (archive, ARCHIVE, WRITE), (unarchive, UNARCHIVE, RELEASE),
    ):
        server.tool(name=fn.__name__, description=description + RESULT,
                    annotations=annotations)(logged_tool(fn))
