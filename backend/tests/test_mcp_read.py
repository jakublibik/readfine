"""The MCP tools give a reader their own data and nobody else's, and nothing that must
not reach a language model (share token, feed address).

Two readers get the same kinds of things (folder, label, saved search, filter, profile,
state on a shared article), each marked with their own word. Every read tool is then
called as both: the caller's word must be in the answer, the other's must not. A tool
missing from the lists below fails test_every_tool_has_an_isolation_test.
"""
import json
import time
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.mcp import tools_read
from app.mcp.text import html_to_text, take_part, weighted_length
from app.mcp.tools_read import _encode_cursor, _without_feed_address
from app.models.article import Article, UserArticleState
from app.models.feed import Feed, Folder, UserFeed
from app.models.filter import Filter, FilterAction, FilterCondition
from app.models.label import ArticleLabel, Label
from app.models.saved_search import SavedSearch
from app.models.settings import AppSettings
from app.models.user import UserSettings
from tests.test_mcp_endpoint import env  # noqa: F401  (fixture)
from tests.test_mcp_write import world  # noqa: F401  (fixture)

# ruff: noqa: F811

MARK = {"user": "MINEWORD", "other": "THEIRSWORD"}
TOKEN = {"user": "read", "other": "other"}
# A rare word: a common one makes every search rank half the dev DB.
WORD = "zyxsharedword"
NOW = datetime.now(timezone.utc)

# Arguments that make each tool show the caller's marked data. {names} are ids.
READ_CALLS = {
    "list_articles": [{}, {"labeled": True}, {"starred": True}, {"q": WORD},
                      {"label_id": "{label}"}, {"view_id": "{view}"}, {"folder_id": "{folder}"}],
    "get_article": [{"article_id": "{first}"}],
    "list_feeds": [{}, {"folder_id": "{folder}"}],
    "list_folders": [{}],
    "list_labels": [{}],
    "list_saved_searches": [{}],
    "list_filters": [{}],
    "get_counts": [{}],
    "get_interest_profile": [{}],
    "get_reading_stats": [{}, {"folder_id": "{folder}"}],
}
# whoami: test_both_protocol_versions_... and test_concurrent_users_... in
# test_mcp_endpoint. The writes: test_mcp_write.
COVERED_ELSEWHERE = {"whoami", "mark_read", "mark_unread", "star", "unstar", "archive",
                     "unarchive"}
TEST_ONLY = {"t_write", "t_crash", "t_slow"}  # added by the env fixture


@pytest_asyncio.fixture
async def lives(world):
    """The same life for both readers. `first` is in a feed both subscribe to."""
    env = world.env
    world.own = {}
    world.secrets = ["PATHKEY", "QUERYKEY", "SHARETOKEN"]
    async with AsyncSession(env.engine, expire_on_commit=False) as s:
        first = await s.get(Article, world.ids["first"])
        first.title = f"{WORD} news"
        first.content = "<p>shared body</p>"
        feed = await s.get(Feed, first.feed_id)
        world.feed = {"mine": feed.id,
                      "theirs": (await s.get(Article, world.ids["foreign"])).feed_id}
        feed.feed_url += "/PATHKEY/rss?key=QUERYKEY"
        feed.last_error = f"HTTP 404 Not Found: {feed.feed_url.split('?')[0]}?<redacted>"
        # In a story with an article only `other` can reach.
        foreign = await s.get(Article, world.ids["foreign"])
        foreign.story_id, foreign.title = first.story_id, f"{WORD} {MARK['other']}"
        for who, mark in MARK.items():
            uid = env.ids[who]
            folder = Folder(user_id=uid, name=f"{mark} folder")
            label = Label(user_id=uid, name=f"{mark} label")
            view = SavedSearch(user_id=uid, name=f"{mark} view",
                               params={"q": WORD, "sort": "newest"})
            s.add_all([folder, label, view, UserSettings(
                user_id=uid, relevance_terms=f"{mark} term",
                ai_preference_text=f"{mark} profile")])
            await s.flush()
            s.add(ArticleLabel(user_id=uid, article_id=first.id, label_id=label.id))
            s.add(UserArticleState(
                user_id=uid, article_id=first.id, is_starred=True,
                ai_summary=f"{mark} summary", ai_context=f"{mark} context",
                share_token=f"SHARETOKEN{who}{first.id}"))
            s.add(Filter(user_id=uid, name=f"{mark} filter",
                         conditions=[FilterCondition(field="title", operator="contains",
                                                     value=f"{mark} value")],
                         actions=[FilterAction(action_type="label", action_value=str(label.id))]))
            await s.execute(update(UserFeed).where(
                UserFeed.user_id == uid, UserFeed.feed_id == feed.id,
            ).values(custom_title=f"{mark} feed", folder_id=folder.id))
            world.own[who] = {"folder": folder.id, "label": label.id, "view": view.id,
                              "first": first.id}
        await s.commit()
    return world


async def _call(world, tool, args=None, who="user"):
    args = {k: world.own[who][v[1:-1]] if isinstance(v, str) and v.startswith("{") else v
            for k, v in (args or {}).items()}
    async with world.env.client(world.env.tokens[TOKEN[who]]) as c:
        return await c.call_tool(tool, args)


async def _ok(world, tool, args=None, who="user"):
    res = await _call(world, tool, args, who)
    assert not res.is_error, res.content
    return res.structured_content


def _names(world, listed):
    by_id = {v: k for k, v in world.ids.items()}
    return {by_id.get(a["id"], a["id"]) for a in listed["articles"]}


# ── Isolation ─────────────────────────────────────────────────────────────────

async def test_every_tool_has_an_isolation_test(env):
    async with env.client(env.tokens["read"]) as c:
        registered = {t.name for t in (await c.list_tools()).tools}
    assert registered - TEST_ONLY == set(READ_CALLS) | COVERED_ELSEWHERE


@pytest.mark.parametrize("tool", READ_CALLS)
async def test_a_tool_shows_only_the_callers_data(lives, tool):
    for who, other in (("user", "other"), ("other", "user")):
        for args in READ_CALLS[tool]:
            res = await _call(lives, tool, args, who)
            assert not res.is_error, (args, res.content)
            said = json.dumps(res.structured_content) + res.content[0].text
            assert MARK[who] in said, args  # else the check below proves nothing
            assert MARK[other] not in said, args
            for secret in lives.secrets:
                assert secret not in said, args


@pytest.mark.parametrize("tool,arg,kind", [
    ("list_articles", "feed_id", "feed"),
    ("list_articles", "folder_id", "folder"),
    ("list_articles", "label_id", "label"),
    ("list_articles", "view_id", "view"),
    ("list_feeds", "folder_id", "folder"),
    ("get_reading_stats", "folder_id", "folder"),
    ("get_article", "article_id", "article"),
])
async def test_anothers_id_is_not_found_like_a_missing_one(lives, tool, arg, kind):
    theirs = {**lives.own["other"], "feed": lives.feed["theirs"], "article": lives.ids["foreign"]}[kind]
    messages = []
    for value in (theirs, 2**31 - 1):
        res = await _call(lives, tool, {arg: value})
        assert res.is_error
        messages.append(res.content[0].text.replace(str(value), "ID"))
    assert "not found" in messages[0]
    assert messages[0] == messages[1]


@pytest.mark.parametrize("tool,arg", [
    ("get_article", "article_id"), ("list_articles", "feed_id"), ("list_articles", "folder_id"),
    ("list_articles", "label_id"), ("list_articles", "view_id"), ("list_articles", "story_id"),
    ("list_feeds", "folder_id"), ("get_reading_stats", "folder_id"),
])
async def test_an_id_no_column_holds_is_a_bad_argument(lives, tool, arg):
    res = await _call(lives, tool, {arg: 2**63})
    assert res.is_error
    assert arg in res.content[0].text and "Internal error" not in res.content[0].text


async def test_folder_0_lists_feeds_outside_folders(lives):
    # other's second feed is in no folder; the shared one is.
    listed = await _ok(lives, "list_articles", {"folder_id": 0}, who="other")
    assert _names(lives, listed) == {"foreign", "kept"}


async def test_a_retention_stub_is_not_found(lives):
    assert (await _call(lives, "get_article", {"article_id": lives.ids["stub"]})).is_error
    assert "stub" not in _names(lives, await _ok(lives, "list_articles"))


async def test_story_and_search_stop_at_what_the_reader_can_reach(lives):
    story = lives.ids["first"]
    assert _names(lives, await _ok(lives, "list_articles", {"story_id": story})) == {"first", "second"}
    assert _names(lives, await _ok(lives, "list_articles", {"story_id": story}, "other")) \
        == {"first", "second", "foreign"}
    assert _names(lives, await _ok(lives, "list_articles", {"q": WORD, "with_total": True})) == {"first"}


async def test_a_forged_cursor_only_moves_the_start(lives):
    class Row:
        sort_ts, id, sort_key = NOW + timedelta(days=1), lives.ids["foreign"], None
    listed = await _ok(lives, "list_articles", {"cursor": _encode_cursor("newest", Row)})
    assert _names(lives, listed) == {"first", "second"}
    for bad in ("nonsense", _encode_cursor("oldest", Row)):
        assert (await _call(lives, "list_articles", {"cursor": bad})).is_error


async def test_stored_foreign_ids_open_nothing(lives):
    """A saved search or filter row naming another reader's feed and label."""
    feed, label = lives.feed["theirs"], lives.own["other"]["label"]
    async with AsyncSession(lives.env.engine, expire_on_commit=False) as s:
        views = [SavedSearch(user_id=lives.env.ids["user"], name=name, params=params)
                 for name, params in (
                     ("by feed", {"sort": "newest", "scope_include": [f"feed:{feed}"]}),
                     ("by label", {"sort": "newest", "label_filter": [f"label:{label}"]}))]
        s.add_all(views)
        s.add(Filter(user_id=lives.env.ids["user"], name="f",
                     scope_include=json.dumps([f"feed:{feed}"]),
                     actions=[FilterAction(action_type="label", action_value=str(label))]))
        await s.commit()
    # `kept` is in that feed, but the reader starred it, so it is theirs to see.
    assert _names(lives, await _ok(lives, "list_articles", {"view_id": views[0].id})) <= {"kept"}
    assert _names(lives, await _ok(lives, "list_articles", {"view_id": views[1].id})) == set()

    searches = {v["name"]: v for v in (await _ok(lives, "list_saved_searches"))["saved_searches"]}
    assert searches["by feed"]["scope"] == [{"token": f"feed:{feed}", "name": None}]
    assert searches["by label"]["labels"] == [{"token": f"label:{label}", "name": None}]
    (f,) = [f for f in (await _ok(lives, "list_filters"))["filters"] if f["name"] == "f"]
    assert f["scope_include"][0]["name"] is None and f["actions"][0]["label_name"] is None


# ── Filters that are ours, not the service's ──────────────────────────────────

async def test_labeled_lists_an_article_once(lives):
    async with AsyncSession(lives.env.engine) as s:
        uid = lives.env.ids["user"]
        second = Label(user_id=uid, name="second label")
        s.add(second)
        await s.flush()
        s.add_all(ArticleLabel(user_id=uid, article_id=lives.ids[a], label_id=second.id)
                  for a in ("first", "kept"))
        await s.commit()
    listed = await _ok(lives, "list_articles", {"labeled": True, "with_total": True})
    assert len(listed["articles"]) == listed["total"] == 2
    assert _names(lives, listed) == {"first", "kept"}
    assert _names(lives, await _ok(lives, "list_articles", {"labeled": True, "label_id": "{label}"})) == {"first"}
    assert (await _ok(lives, "get_counts"))["unread_labeled"] == 2


@pytest.mark.parametrize("extra", [{"labeled": True}, {"starred": True}, {"q": "x"},
                                   {"read_status": "read"}, {"sort": "score"}])
async def test_a_saved_search_takes_no_other_filter(lives, extra):
    res = await _call(lives, "list_articles", {"view_id": "{view}", **extra})
    assert res.is_error and "view_id" in res.content[0].text


# ── Size and paging ───────────────────────────────────────────────────────────

async def test_pages_are_capped_and_skip_nothing_after_mark_read(lives):
    n = tools_read.MAX_LIST_LIMIT + 5
    async with AsyncSession(lives.env.engine, expire_on_commit=False) as s:
        tag = f"page{lives.ids['first']}-"
        # Pairs share a date, so the page break has to fall back on the id.
        added = [Article(feed_id=lives.feed["mine"], guid=f"{tag}{i}", guid_hash=f"{tag}{i}",
                         title=f"p{i}", published_at=NOW - timedelta(hours=i // 2))
                 for i in range(n)]
        s.add_all(added)
        await s.commit()
        wanted = {a.id for a in added} | {lives.ids["first"], lives.ids["second"]}
    # The feed's cleanup leaves articles behind (feed_id is SET NULL), so it is ours.
    try:
        seen, cursor, sizes = [], None, []
        while True:
            args = {"read_status": "unread", "limit": 500, **({"cursor": cursor} if cursor else {})}
            page = await _ok(lives, "list_articles", args)
            ids = [a["id"] for a in page["articles"]]
            seen += ids
            sizes.append(len(ids))
            async with lives.env.client(lives.env.tokens["write"]) as c:
                await c.call_tool("mark_read", {"article_ids": ids})
            cursor = page["next_cursor"]
            if cursor is None:
                break
        assert sizes == [tools_read.MAX_LIST_LIMIT, len(wanted) - tools_read.MAX_LIST_LIMIT]
        assert len(seen) == len(set(seen)) and set(seen) == wanted
    finally:
        async with AsyncSession(lives.env.engine) as s:
            for a in (await s.scalars(select(Article).where(Article.guid.like(f"{tag}%")))).all():
                await s.delete(a)
            await s.commit()


async def test_feed_lists_are_capped(lives, monkeypatch):
    monkeypatch.setattr(tools_read, "MAX_FEEDS", 1)
    monkeypatch.setattr(tools_read, "MAX_COUNTED_FEEDS", 1)
    for tool in ("list_feeds", "get_reading_stats"):
        res = await _ok(lives, tool, who="other")
        assert (len(res["feeds"]), res["total_feeds"], res["truncated"]) == (1, 2, True), tool
        res = await _ok(lives, tool, {"folder_id": "{folder}"}, who="other")
        assert (res["total_feeds"], res["truncated"]) == (1, False), tool
    counts = await _ok(lives, "get_counts", who="other")
    assert counts["feeds_truncated"] and len(counts["feeds"]) == 1


async def test_stats_stop_at_the_purge_horizon(lives):
    async with AsyncSession(lives.env.engine) as s:
        kept = await s.scalar(select(AppSettings.default_purge_after_days))
    assert (await _ok(lives, "get_reading_stats", {"days": 365}))["days"] == min(365, kept or 365)
    assert (await _ok(lives, "get_reading_stats", {"days": 7}))["days"] == 7


async def test_get_article_reads_on_in_plain_text(lives):
    paragraphs = [f"Paragraph {i} " + "word " * 100 for i in range(60)]
    async with AsyncSession(lives.env.engine) as s:
        await s.execute(update(Article).where(Article.id == lives.ids["first"]).values(
            content="<script>evil()</script>" + "".join(f"<p><b>{p}</b> &amp; so</p>" for p in paragraphs)))
        await s.commit()
    parts, offset = [], 0
    while offset is not None:
        got = await _ok(lives, "get_article", {"article_id": "{first}", "offset": offset})
        assert got["truncated"] == (got["next_offset"] is not None)
        assert len(got["text"]) <= tools_read.TEXT_BUDGET
        parts.append(got["text"])
        offset = got["next_offset"]
    assert len(parts) > 1
    whole = "\n\n".join(parts)
    assert len(whole) == got["total_chars"]
    assert "<" not in whole and "evil" not in whole and "&amp;" not in whole
    assert [p.split(" word")[0] for p in whole.split("\n\n")] == [f"Paragraph {i}" for i in range(60)]


# ── Without a database ────────────────────────────────────────────────────────

FEED = "https://ex.invalid/rss/PATHKEY?key=QUERYKEY"


@pytest.mark.parametrize("message", [
    f"boom at {FEED}",
    "HTTP 404 Not Found: https://ex.invalid/rss/PATHKEY?<redacted>",
    "HTTP 404 Not Found: https://ex.invalid/rss/PATHK",       # cut at 500 characters
    "Redirect blocked: HTTPS://old.invalid/PATHKEY/feed",     # an address it had before
])
def test_fetch_error_loses_every_address(message):
    shown = _without_feed_address(message, FEED)
    assert "PATHK" not in shown and "QUERYKEY" not in shown and "invalid" not in shown
    assert shown.split(" ")[0] == message.split(" ")[0]


def test_fetch_error_without_an_address_is_kept():
    assert _without_feed_address("Read timeout", FEED) == "Read timeout"
    assert _without_feed_address(None, FEED) is None


def test_html_to_text_keeps_the_layout():
    assert html_to_text("<h2>T</h2><p>a<br>b</p><ul><li><p>x</p></li><li>y</li></ul><!-- c -->") \
        == "T\n\na\nb\n\n- x\n\n- y"
    assert html_to_text(None) == ""


def test_html_to_text_is_not_fooled_by_attributes():
    # The sanitizer leaves both in an attribute as they are.
    assert html_to_text('<p>a</p><img alt="<!--"><p>b</p><img alt="-->"><p title="x > y">c</p>') \
        == "a\n\nb\n\nc"
    start = time.perf_counter()
    assert html_to_text(f'<p>a</p><img alt="{"<!--" * 50_000}">') == "a"
    assert time.perf_counter() - start < 2  # took about 25 s when patterns read attributes


@pytest.mark.parametrize("text", ["word " * 50, "x" * 200, "漢字" * 60, "a\n\nb\n\n" * 40])
def test_take_part_always_moves_on_and_stays_in_budget(text):
    offset, parts = 0, 0
    while offset is not None:
        part, following = take_part(text, offset, 50)
        assert part and weighted_length(part) <= 50
        assert following is None or following > offset
        offset, parts = following, parts + 1
    assert parts > 1


async def test_an_undated_article_has_the_same_date_in_the_list_and_alone(world):  # noqa: F811
    async with world.env.client(world.env.tokens["read"]) as c:
        rows = (await c.call_tool("list_articles", {})).structured_content["articles"]
        one = (await c.call_tool("get_article", {"article_id": world.ids["first"]})).structured_content
    listed = next(a["published"] for a in rows if a["id"] == world.ids["first"])
    assert listed is not None and one["published"] == listed
