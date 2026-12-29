"""The read tools. They call the service layer, never the routers, and read nothing
but what the web shows the same reader. Reading starts nothing: no extraction, no
summary, nothing marked read.

The descriptions are what the model reads to decide which tool to call and how, so
they say what the web would show by itself: which articles a view covers, how stories
fold, what the numbers count.
"""
import base64
import binascii
import json
import re
from datetime import datetime
from typing import Annotated, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field
from sqlalchemy import func, select

from app.mcp.context import logged_tool, mcp_session, principal
from app.mcp.schemas import (
    ArticleDetail, ArticleItem, ArticleList, Counts, FeedCount, FeedInfo, FeedList,
    DailyReads, FeedStat, FilterAction, FilterCondition, FilterInfo, FilterList,
    InterestProfile, LabelStat, ReadingStats,
    FolderCount, FolderList, FolderRef, LabelCount, LabelItem, LabelList, LabelRef, Ref,
    SavedSearchInfo, SavedSearchList, ScoreCondition,
)
from app.mcp.text import html_to_text, take_part, unescape_snippet
from app.models.feed import Feed, Folder, UserFeed
from app.models.label import Label
from app.models.settings import AppSettings
from app.models.user import User, UserSettings
from app.services import article as article_service
from app.services.counts_service import sidebar_counts, story_dedup_of
from app.services.feed import list_user_feeds
from app.services.filter_service import list_filters as service_list_filters
from app.services.folder_service import folder_order_clause, get_folder, get_folder_order
from app.services.label_service import list_labels
from app.services.saved_search_service import (
    get_saved_search, list_saved_searches, view_filters,
)
from app.services.relevance_service import parse_terms
from app.services.search_params import list_kwargs
from app.services import stats_service
from app.utils.datetime_format import current_viewer_tz
from app.utils.url_validator import redact_url
from app.services.story_service import DEDUP_OFF

MAX_LIST_LIMIT = 50
DEFAULT_LIST_LIMIT = 20
# Per get_article call, in weighted characters (see app.mcp.text): about 3k tokens
# of English, 4k of Chinese. The SDK sends a result twice, as text and as structured
# content, and Claude Code refuses a result over 25k tokens.
TEXT_BUDGET = 12_000
# Feeds per list_feeds / get_reading_stats result (~300 characters each), and per
# get_counts (~50 each). An OPML import can bring hundreds; past this the model is
# told to ask per folder.
MAX_FEEDS = 150
MAX_COUNTED_FEEDS = 400

# What the id columns hold. A larger number is a bad argument the model can correct,
# not a database error.
MAX_INT = 2**31 - 1
MAX_BIGINT = 2**63 - 1

FolderFilter = Annotated[int | None, Field(
    ge=0, le=MAX_INT,
    description="Only feeds in this folder (folder_id from list_folders; 0 = feeds "
                "outside any folder).")]

READ_ONLY = {"readOnlyHint": True, "openWorldHint": False}

ReadStatus = Literal["unread", "read", "engaged", "not_engaged"]
SortOrder = Literal["newest", "oldest", "score", "best_match"]
# The service calls the search-rank order "relevance". Not here: next to the
# relevance scores a reader sets up, the model would take it for those.
_SERVICE_SORT = {"best_match": "relevance"}


async def _user(session) -> User:
    return await session.get(User, principal().user_id)


def _scores(ai: float | None, basic: float | None) -> dict:
    """The score the list shows (AI, else basic) and which of the two it is."""
    if ai is not None:
        return {"score": round(ai * 100), "score_source": "ai"}
    if basic is not None:
        return {"score": round(basic * 100), "score_source": "basic"}
    return {"score": None, "score_source": None}


def _labels(raw: list[dict]) -> list[LabelRef]:
    return [LabelRef(id=label["id"], name=label["name"]) for label in raw]


# ── cursor ────────────────────────────────────────────────────────────────────
# The service pages by keyset: the last row's date and id, and its sort key when the
# order leads with a score or a search rank. The client gets them as one opaque
# string. A forged cursor only moves where a page starts; what the reader may see is
# decided by the query, never by the cursor.

def _encode_cursor(sort: str, item) -> str:
    raw = json.dumps({"s": sort, "t": item.sort_ts.isoformat(), "i": item.id,
                      "k": item.sort_key}, separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode_cursor(cursor: str, sort: str) -> dict:
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        decoded = {
            "cursor_ts": datetime.fromisoformat(data["t"]),
            "cursor_id": int(data["i"]),
            "cursor_key": None if data["k"] is None else float(data["k"]),
        }
        same_sort = data["s"] == sort
    except (binascii.Error, ValueError, TypeError, KeyError, UnicodeDecodeError):
        raise ToolError("Invalid cursor. Use next_cursor exactly as a previous call "
                        "returned it, or leave it out to start from the first page.")
    if not same_sort:
        raise ToolError("This cursor belongs to a different sort order. Repeat the "
                        "call with the same filters and sort as the one that returned it.")
    return decoded


# ── the tools ─────────────────────────────────────────────────────────────────

LIST_ARTICLES = """\
List the reader's articles, newest first unless `sort` says otherwise. Returns short
entries (title, source, date, score, a snippet, read state, labels); call
get_article for the full text of one.

Which articles a call covers:
- With no filter, every article from the reader's subscriptions, read or not.
- `feed_id`, `folder_id`: one subscription or one folder (ids from list_feeds and
  list_folders).
- `starred`, `saved`, `archived`, `labeled` (any label), `label_id` (one label): what
  the reader marked, including articles from feeds they have since left.
- `q`: full-text search over title and body, in subscriptions and in what the reader
  starred, archived or saved. Supports "exact phrase", -exclude, OR and prefix*.
- `story_id`: every article of one story the reader can see, i.e. how the other
  sources covered it.
- `view_id`: what one of the reader's saved searches lists (list_saved_searches), in
  its own order. Its stored filters replace every other filter here except
  read_status "unread".
Filters combine with AND.

Common questions: "what's important from the last week" is sort="score" with
since_days=7 (add min_score to drop the weak ones); "what haven't I read" is
read_status="unread".

Stories are not folded: several articles about one story come back as separate
entries sharing a story_id, so the list can hold more entries than get_counts shows
for the same view."""


async def list_articles(
    feed_id: Annotated[int | None, Field(
        ge=1, le=MAX_INT, description="Only this feed (feed_id from list_feeds).")] = None,
    folder_id: FolderFilter = None,
    label_id: Annotated[int | None, Field(
        ge=1, le=MAX_INT, description="Only articles with this label.")] = None,
    labeled: Annotated[bool, Field(
        description="Only articles with at least one label, whichever it is. One call "
                    "instead of one per label; each entry lists its labels.")] = False,
    starred: Annotated[bool, Field(description="Only starred articles.")] = False,
    saved: Annotated[bool, Field(description="Only articles the reader saved by URL.")] = False,
    archived: Annotated[bool, Field(description="Only archived articles.")] = False,
    read_status: Annotated[ReadStatus | None, Field(
        description="unread / read go by the read flag (which scrolling past and "
                    "mark-all-read also set). engaged = the reader actually read it "
                    "(30+ seconds on it, or opened the original); not_engaged = the rest.",
    )] = None,
    q: Annotated[str | None, Field(description="Full-text search query.")] = None,
    min_score: Annotated[int | None, Field(
        ge=0, le=100,
        description="Only articles scored at least this (0 to 100, the `score` field). "
                    "Leaves out unscored articles.")] = None,
    since_days: Annotated[int | None, Field(
        ge=1, le=3650, description="Only articles published in the last N days.")] = None,
    sort: Annotated[SortOrder | None, Field(
        description="newest (default), oldest, score (most relevant to this reader "
                    "first, unscored last), or best_match (best search match first; "
                    "the default when q is given, the same as newest without q). "
                    "best_match ranks up to "
                    f"{article_service.MAX_RANKED_MATCHES} matches, title matches "
                    "first; any others follow, newest first.",
    )] = None,
    story_id: Annotated[int | None, Field(
        ge=1, le=MAX_BIGINT, description="Only articles of this story (story_id from another entry).")] = None,
    view_id: Annotated[int | None, Field(
        ge=1, le=MAX_INT, description="A saved search id from list_saved_searches.")] = None,
    limit: Annotated[int, Field(description=f"Entries per page, at most {MAX_LIST_LIMIT}.")] = DEFAULT_LIST_LIMIT,
    cursor: Annotated[str | None, Field(
        description="next_cursor from the previous page of the same query.")] = None,
    with_total: Annotated[bool, Field(
        description="Also count all matching articles (`total`). Costs an extra query; "
                    "ask only when the number is the question.")] = False,
) -> ArticleList:
    limit = max(1, min(limit, MAX_LIST_LIMIT))
    async with mcp_session() as session:
        user = await _user(session)
        if view_id is not None:
            others = (feed_id, folder_id, label_id, q, since_days, sort, min_score, story_id)
            if any(v is not None for v in others) or starred or saved or archived \
                    or labeled or read_status not in (None, "unread"):
                raise ToolError("view_id lists a saved search with its own filters and "
                                "order; only read_status=\"unread\" can be added to it.")
            search = await get_saved_search(session, user.id, view_id)
            if search is None:
                raise ToolError(f"Saved search {view_id} not found.")
            sort_order = list_kwargs(search.params)["sort"]
            filters = dict(view_filters(search.params),
                           unread_only=read_status == "unread")
        else:
            await _check_ids(session, user.id, feed_id, folder_id, label_id)
            sort_order = _SERVICE_SORT.get(sort, sort) or (
                "relevance" if q and q.strip() else "newest")
            filters = dict(
                feed_id=feed_id, folder_id=folder_id, label_id=label_id,
                starred_only=starred, saved_only=saved, archived_only=archived,
                labeled_only=labeled, read_status=read_status, q=(q or None), since_days=since_days,
                story_id=story_id,
                # The score the list shows (AI, else basic), as `score` reports it.
                score_op="gte" if min_score is not None else None, score_val=min_score,
            )
        keyset = _decode_cursor(cursor, sort_order) if cursor else {}
        # One more than asked tells whether there is a next page.
        rows = await article_service.list_articles(
            user, session, **filters, sort_order=sort_order, limit=limit + 1, **keyset)
        # Articles, not stories: the list doesn't fold them either.
        total = (await article_service.count_articles(user, session, collapsing=False, **filters)
                 if with_total else None)
    page = rows[:limit]
    return ArticleList(
        articles=[_item(row) for row in page],
        next_cursor=_encode_cursor(sort_order, page[-1]) if len(rows) > limit else None,
        total=total,
    )


async def _check_ids(session, user_id: int, feed_id, folder_id, label_id) -> None:
    """A clear error for an id the reader doesn't have, instead of an empty list the
    model might take for "nothing new". Another reader's id is "not found" too."""
    if feed_id is not None and await session.scalar(
            select(UserFeed.id).where(UserFeed.user_id == user_id,
                                      UserFeed.feed_id == feed_id)) is None:
        raise ToolError(f"Feed {feed_id} not found among the reader's subscriptions.")
    await _check_folder(session, user_id, folder_id)
    if label_id is not None and await session.scalar(
            select(Label.id).where(Label.user_id == user_id, Label.id == label_id)) is None:
        raise ToolError(f"Label {label_id} not found.")


def _item(row) -> ArticleItem:
    return ArticleItem(
        id=row.id, title=row.title, translated_title=row.translated_title,
        author=row.author, url=row.url, feed_id=row.feed_id, feed_title=row.feed_title,
        published=row.sort_ts, **_scores(row.ai_score, row.lexical_score),
        is_read=row.is_read, is_starred=row.is_starred, is_archived=row.is_archived,
        is_saved=row.is_saved, labels=_labels(row.labels), story_id=row.story_id,
        snippet=unescape_snippet(row.snippet),
    )


GET_ARTICLE = """\
Read one article: its full text as plain text, plus what Readfine's AI already wrote
about it for this reader, if anything (a summary, and background in ai_context).
A long article comes in parts: when `truncated` is true, call again with `offset`
set to `next_offset` to read on.
Reading here does not mark the article read."""


async def get_article(
    article_id: Annotated[int, Field(
        ge=1, le=MAX_BIGINT, description="An article id from list_articles.")],
    offset: Annotated[int, Field(
        ge=0, description="Where to start in the text; next_offset of the previous part.")] = 0,
) -> ArticleDetail:
    async with mcp_session() as session:
        user = await _user(session)
        article = await article_service.get_article(user, article_id, session)
    if article is None:
        raise ToolError(f"Article {article_id} not found.")
    # The extracted page if there is one, else what the feed carried, else the
    # page's own description (an article saved by URL that wouldn't extract).
    text = html_to_text(article.readable_content or article.content or article.summary)
    offset = min(offset, len(text))
    part, next_offset = take_part(text, offset, TEXT_BUDGET)
    return ArticleDetail(
        id=article.id, title=article.title, translated_title=article.translated_title,
        author=article.author, url=article.url, feed_id=article.feed_id,
        feed_title=article.feed_title,
        published=article.published_at, **_scores(article.ai_score, article.lexical_score),
        is_read=article.is_read, is_starred=article.is_starred,
        is_archived=article.is_archived, is_saved=article.is_saved,
        labels=_labels(article.labels), story_id=article.story_id,
        text=part, offset=offset, total_chars=len(text),
        truncated=next_offset is not None, next_offset=next_offset,
        ai_summary=article.ai_summary, ai_context=article.ai_context,
    )


async def _check_folder(session, user_id: int, folder_id: int | None) -> None:
    if folder_id and await get_folder(session, user_id, folder_id) is None:
        raise ToolError(f"Folder {folder_id} not found.")


def _in_folder(uf_folder_id: int | None, folder_id: int | None) -> bool:
    return folder_id is None or (uf_folder_id or 0) == folder_id


async def list_feeds(folder_id: FolderFilter = None) -> FeedList:
    async with mcp_session() as session:
        user = await _user(session)
        await _check_folder(session, user.id, folder_id)
        order = await get_folder_order(session, user.id)
        subs = await list_user_feeds(user, session, include_unread=True, folder_order=order)
    subs = [uf for uf in subs if _in_folder(uf.folder_id, folder_id)]
    return FeedList(total_feeds=len(subs), truncated=len(subs) > MAX_FEEDS, feeds=[
        FeedInfo(
            feed_id=uf.feed_id, title=uf.custom_title or uf.feed.title,
            folder_id=uf.folder_id, folder_name=uf.folder.name if uf.folder else None,
            unread=uf.unread_count, site_url=uf.feed.site_url, status=uf.feed.status,
            last_fetched=uf.feed.last_fetched_at,
            fetch_error=_without_feed_address(uf.feed.last_error, uf.feed.feed_url),
        )
        for uf in subs[:MAX_FEEDS]
    ])


_ADDRESS_RE = re.compile(r"\bhttps?:\S+", re.I)


def _without_feed_address(message: str | None, feed_url: str) -> str | None:
    """A fetch error without the feed's address. The stored message quotes it with
    only the query string and credentials taken out (failure._redacted), and a
    private feed may keep its key in the path, which must not reach a model.

    Any other address goes too: the stored message is cut at 500 characters, which can
    leave part of a long address, and it may quote one the feed has since left."""
    if not message:
        return message
    for address in (feed_url, redact_url(feed_url)):
        if address:
            message = message.replace(address, "the feed address")
    return _ADDRESS_RE.sub("an address", message)


async def list_folders() -> FolderList:
    async with mcp_session() as session:
        user_id = principal().user_id
        order = await get_folder_order(session, user_id)
        folders = (await session.scalars(
            select(Folder).where(Folder.user_id == user_id)
            .order_by(*folder_order_clause(order)))).all()
    return FolderList(folders=[FolderRef(folder_id=f.id, name=f.name) for f in folders])


async def list_labels_tool() -> LabelList:
    async with mcp_session() as session:
        labels = await list_labels(await _user(session), session)
    return LabelList(labels=[LabelItem(label_id=label.id, name=label.name) for label in labels])


async def list_saved_searches_tool() -> SavedSearchList:
    async with mcp_session() as session:
        user_id = principal().user_id
        searches = await list_saved_searches(session, user_id)
        names = await _ref_names(session, user_id)
    out = []
    for search in searches:
        p = search.params
        sort = p.get("sort", "relevance")
        score = None
        if p.get("score_op") in ("gte", "lt") and p.get("score_val") is not None:
            score = ScoreCondition(source=p.get("score_source", "relevance"),
                                   operator=p["score_op"], value=p["score_val"])
        out.append(SavedSearchInfo(
            view_id=search.id, name=search.name, q=p.get("q"),
            sort="best_match" if sort == "relevance" else sort,
            read_status=p.get("read_status"), state=p.get("state"),
            since_days=p.get("since_days"), score=score,
            scope=_refs(p.get("scope_include"), names),
            labels=_refs(p.get("label_filter"), names),
        ))
    return SavedSearchList(saved_searches=out)


async def _ref_names(session, user_id: int) -> dict[str, str]:
    """Token to name for the reader's feeds, folders and labels, for the tokens that
    filters and saved searches store."""
    names: dict[str, str] = {"folder:0": "Feeds outside a folder", "any": "Any label"}
    for feed_id, title in (await session.execute(
            select(UserFeed.feed_id, func.coalesce(UserFeed.custom_title, Feed.title))
            .join(Feed, Feed.id == UserFeed.feed_id)
            .where(UserFeed.user_id == user_id))).all():
        names[f"feed:{feed_id}"] = title
    for folder_id, name in (await session.execute(
            select(Folder.id, Folder.name).where(Folder.user_id == user_id))).all():
        names[f"folder:{folder_id}"] = name
    for label_id, name in (await session.execute(
            select(Label.id, Label.name).where(Label.user_id == user_id))).all():
        names[f"label:{label_id}"] = name
    return names


def _refs(tokens, names: dict[str, str]) -> list[Ref]:
    return [Ref(token=t, name=names.get(t)) for t in tokens or [] if isinstance(t, str)]


GET_COUNTS = """\
Unread counts, as the sidebar shows them: in total, for starred, saved, archived
and labeled, per folder, per feed and per label. Cheaper than listing articles when
the question is only "how much is new".

If stories_folded is true, the total, folder and label counts count a story covered
by several sources once, while list_articles returns each of its articles. Feed
counts (and list_feeds) always count every article."""


async def get_counts() -> Counts:
    async with mcp_session() as session:
        user_id = principal().user_id
        order = await get_folder_order(session, user_id)
        subs = (await session.execute(
            select(UserFeed.feed_id, UserFeed.folder_id, Folder.name,
                   func.coalesce(UserFeed.custom_title, Feed.title).label("title"))
            .join(Feed, Feed.id == UserFeed.feed_id)
            .outerjoin(Folder, Folder.id == UserFeed.folder_id)
            .where(UserFeed.user_id == user_id)
            .order_by(*folder_order_clause(order)))).all()
        labels = (await session.execute(
            select(Label.id, Label.name).where(Label.user_id == user_id)
            .order_by(Label.position))).all()
        story_dedup = await story_dedup_of(session, user_id)
        c = await sidebar_counts(
            session, user_id, feed_ids=[s.feed_id for s in subs],
            label_ids=[label.id for label in labels], story_dedup=story_dedup)
    folder_names: dict[int | None, str | None] = {}
    for s in subs:
        folder_names.setdefault(s.folder_id, s.name)
    feed_counts = [FeedCount(feed_id=s.feed_id, title=s.title,
                             unread=c.feed_unread_counts.get(s.feed_id, 0)) for s in subs]
    if len(feed_counts) > MAX_COUNTED_FEEDS:
        feed_counts.sort(key=lambda fc: fc.unread, reverse=True)
    # Feeds outside a folder last, as in the sidebar.
    folder_ids = [f for f in folder_names if f is not None]
    if None in folder_names:
        folder_ids.append(None)
    return Counts(
        stories_folded=story_dedup != DEDUP_OFF,
        unread_total=c.nav_unread, unread_starred=c.nav_unread_starred,
        unread_saved=c.nav_unread_saved, unread_archived=c.nav_unread_archived,
        unread_labeled=c.nav_unread_labeled,
        folders=[FolderCount(folder_id=f, name=folder_names[f],
                             unread=c.folder_unread_counts.get(f, 0)) for f in folder_ids],
        feeds=feed_counts[:MAX_COUNTED_FEEDS],
        feeds_truncated=len(feed_counts) > MAX_COUNTED_FEEDS,
        labels=[LabelCount(label_id=label.id, name=label.name,
                           unread=c.label_unread_counts.get(label.id, 0)) for label in labels],
    )


LIST_FILTERS = """\
The reader's filters, in the order they run: rules that act on new articles as they
arrive (add a label, mark read, star, archive). Use it to explain why an article
carries a label, came in already read, or never showed up as unread.

Each filter runs on articles in its scope whose conditions hold (all of them for
match AND, any for OR). Condition fields: title, content, title_or_content, author,
url; published_at (value a YYYY-MM-DD date); ai_score, basic_score and
relevance_score (AI score, else basic), each 0 to 100. Operators: contains,
not_contains, equals, regex, gt, lt, and gte (at least) for scores. A filter that
reads ai_score runs once the AI has scored the article, the rest when it is fetched.
Filters act on articles as they arrive; running one over older articles is a separate
step the reader takes in Readfine, so older articles may not reflect a recent filter."""


async def list_filters() -> FilterList:
    async with mcp_session() as session:
        user_id = principal().user_id
        filters = await service_list_filters(user_id, session)
        names = await _ref_names(session, user_id)
    return FilterList(filters=[
        FilterInfo(
            id=f.id, name=f.name, active=f.is_active, disabled_reason=f.disabled_reason,
            match=f.match_operator, stop_on_match=f.stop_on_match,
            scope_include=_refs(f.scope_include, names),
            scope_except=_refs(f.scope_except, names),
            conditions=[FilterCondition(field=c.field, operator=c.operator, value=c.value)
                        for c in f.conditions],
            actions=[_filter_action(a.action_type, a.action_value, names)
                     for a in f.actions],
        )
        for f in filters
    ])


def _filter_action(kind: str, value: str | None, names: dict[str, str]) -> FilterAction:
    label_id = None
    if kind == "label" and value and value.isdigit():
        label_id = int(value)
    return FilterAction(action=kind, label_id=label_id,
                        label_name=names.get(f"label:{label_id}") if label_id else None)


GET_INTEREST_PROFILE = """\
What Readfine scores articles against for this reader: the terms of the basic score
and the AI's description of their interests. Use it to explain a score, or to suggest
terms that would catch what the reader actually reads (compare with
get_reading_stats and the articles they star)."""


async def get_interest_profile() -> InterestProfile:
    async with mcp_session() as session:
        s = await session.scalar(
            select(UserSettings).where(UserSettings.user_id == principal().user_id))
    if s is None:
        return InterestProfile(basic_scoring_enabled=True, relevance_terms=[],
                               relevance_terms_updated=None, ai_profile=None,
                               ai_profile_source=None, ai_profile_updated=None)
    return InterestProfile(
        basic_scoring_enabled=s.basic_scoring_enabled,
        relevance_terms=parse_terms(s.relevance_terms),
        relevance_terms_updated=s.relevance_terms_updated_at,
        ai_profile=s.ai_preference_text, ai_profile_source=s.ai_preference_source,
        ai_profile_updated=s.ai_preference_updated_at,
    )


GET_READING_STATS = """\
How the reader actually reads, from the Stats page: per feed and per label over the
last `days`, how much arrived and how much they really read (30+ seconds on it, or
opened the original), starred and labeled; plus habits (streak, active hour and day,
reads per day). Use it for "which feeds do I never read", "what do I care about".
Feeds come busiest first, at most 150; with more, `truncated` is true and folder_id
gives the rest folder by folder.
A read here is engagement, not the read flag: scrolling past or mark-all-read does
not count.
Old articles nobody read are deleted while read ones are kept longer, so the period
is cut to how long this instance keeps articles: `days` in the answer is the period
actually used. Say so if it is shorter than what the reader asked about.
Starred, archived and saved articles are kept for good; list_articles still finds
them, whatever their age."""

_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


async def get_reading_stats(
    days: Annotated[int, Field(ge=1, le=365, description="Period in days back, 30 by default. Cut to how long articles are kept.")] = 30,
    folder_id: FolderFilter = None,
) -> ReadingStats:
    async with mcp_session() as session:
        user_id = principal().user_id
        await _check_folder(session, user_id, folder_id)
        # Past the purge horizon only the read articles are left, and every feed would
        # look well read. None means nothing is purged by age.
        kept_days = await session.scalar(
            select(AppSettings.default_purge_after_days).where(AppSettings.id == 1))
        if kept_days:
            days = min(days, kept_days)
        tz = await session.scalar(
            select(UserSettings.timezone).where(UserSettings.user_id == user_id)) or "UTC"
        # The services group by the reader's local date through this contextvar,
        # which the web sets per request. Set here for this call only.
        tz_token = current_viewer_tz.set(tz)
        try:
            habits = await stats_service.get_reading_stats(user_id, session, days=days)
            feeds = await stats_service.get_feed_stats(user_id, session, days=days)
            labels = await stats_service.get_label_stats(user_id, session, days=days)
        finally:
            current_viewer_tz.reset(tz_token)
        subs = {uf_id: (feed_id, uf_folder) for uf_id, feed_id, uf_folder in (await session.execute(
            select(UserFeed.id, UserFeed.feed_id, UserFeed.folder_id)
            .where(UserFeed.user_id == user_id))).all()}
    feeds = sorted((f for f in feeds if f.user_feed_id in subs
                    and _in_folder(subs[f.user_feed_id][1], folder_id)),
                   key=lambda f: f.total_articles, reverse=True)
    return ReadingStats(
        days=days, timezone=tz, reading_streak_days=habits.streak,
        reads_last_7_days=[DailyReads(date=d.date, count=d.count) for d in habits.per_day],
        most_active_hour=habits.active_hour,
        most_active_weekday=None if habits.active_day is None else _WEEKDAYS[habits.active_day],
        avg_seconds_read=habits.avg_dwell_seconds,
        avg_hours_to_read=habits.avg_time_to_read_hours,
        labeled_unread=habits.labeled_backlog, starred=habits.starred_backlog,
        feeds=[
            FeedStat(
                feed_id=subs[f.user_feed_id][0], title=f.feed_title,
                articles=f.total_articles, read_pct=f.read_pct,
                starred_pct=f.starred_pct, labeled_pct=f.labeled_pct,
                avg_seconds_read=f.avg_dwell,
                avg_ai_score=None if f.avg_ai_score is None else round(f.avg_ai_score * 100),
            )
            for f in feeds[:MAX_FEEDS]
        ],
        total_feeds=len(feeds), truncated=len(feeds) > MAX_FEEDS,
        labels=[LabelStat(label_id=lr.label_id, name=lr.name, articles=lr.article_count,
                          read_pct=lr.read_rate, starred_pct=lr.star_rate)
                for lr in labels.labels],
    )


def register_read_tools(server: MCPServer) -> None:
    def add(fn, name: str, description: str):
        fn.__name__ = name  # what logged_tool logs; two differ to dodge service names
        server.tool(name=name, description=description, annotations=READ_ONLY)(logged_tool(fn))

    add(list_articles, "list_articles", LIST_ARTICLES)
    add(get_article, "get_article", GET_ARTICLE)
    add(list_feeds, "list_feeds",
        "The reader's subscriptions: feed_id, title, folder, the source's website, "
        "unread count (every article counted, stories not folded), when it was last "
        "fetched and the last fetch error, if any. At most 150 per call: when "
        "`truncated` is true, ask per folder with folder_id.")
    add(list_folders, "list_folders", "The reader's folders, in their sidebar order.")
    add(list_labels_tool, "list_labels", "The labels the reader has made.")
    add(list_saved_searches_tool, "list_saved_searches",
        "The reader's saved searches (views) with what each one filters on. Pass a "
        "view_id to list_articles to list what that search finds.")
    add(get_counts, "get_counts", GET_COUNTS)
    add(list_filters, "list_filters", LIST_FILTERS)
    add(get_interest_profile, "get_interest_profile", GET_INTEREST_PROFILE)
    add(get_reading_stats, "get_reading_stats", GET_READING_STATS)
