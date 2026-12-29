"""The write tools over MCP: only the listed articles the reader can reach
change, stories stay as they are, and a mark never replaces the reader's own read.

Real app, SDK and dev DB, with the throwaway users of test_mcp_endpoint.
"""
import uuid
from datetime import datetime, timezone

import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.article import Article, UserArticleState
from app.models.feed import Feed, UserFeed
from tests.test_mcp_endpoint import env  # noqa: F401  (fixture)

THEN = datetime(2026, 1, 2, tzinfo=timezone.utc)


@pytest_asyncio.fixture
async def world(env):  # noqa: F811
    """`mine` is subscribed by user, `theirs` only by other. first and second share a story."""
    tag = uuid.uuid4().hex
    async with AsyncSession(env.engine, expire_on_commit=False) as s:
        mine, theirs = (Feed(feed_url=f"https://ex.invalid/{tag}/{n}", title=n, status="disabled")
                        for n in ("mine", "theirs"))
        s.add_all([mine, theirs])
        await s.flush()
        s.add_all([UserFeed(user_id=env.ids["user"], feed_id=mine.id),
                   UserFeed(user_id=env.ids["other"], feed_id=mine.id),
                   UserFeed(user_id=env.ids["other"], feed_id=theirs.id)])
        arts = {name: Article(feed_id=feed.id, guid=f"{tag}{name}", guid_hash=f"{tag}{name}",
                              title=name, trimmed_at=THEN if name == "stub" else None)
                for name, feed in (("first", mine), ("second", mine), ("stub", mine),
                                   ("kept", theirs), ("foreign", theirs))}
        s.add_all(arts.values())
        await s.flush()
        arts["first"].story_id = arts["second"].story_id = arts["first"].id
        # Starred, so still reachable though the feed is not subscribed.
        s.add(UserArticleState(user_id=env.ids["user"], article_id=arts["kept"].id, is_starred=True))
        await s.commit()
        ids = {n: a.id for n, a in arts.items()}
        feed_ids = [mine.id, theirs.id]
    try:
        yield _World(env, ids)
    finally:
        async with AsyncSession(env.engine) as s:
            await s.execute(delete(Article).where(Article.id.in_(ids.values())))
            await s.execute(delete(Feed).where(Feed.id.in_(feed_ids)))
            await s.commit()


class _World:
    def __init__(self, env, ids):
        self.env, self.ids = env, ids

    async def call(self, tool, *names, token="write", extra=()):
        async with self.env.client(self.env.tokens[token]) as c:
            return await c.call_tool(tool, {"article_ids": [self.ids[n] for n in names] + list(extra)})

    async def changed(self, tool, *names, **kw):
        res = await self.call(tool, *names, **kw)
        assert not res.is_error, res.content
        by_id = {v: k for k, v in self.ids.items()}
        return {by_id[i] for i in res.structured_content["changed_ids"]}

    async def set_state(self, name, who="user", **values):
        async with AsyncSession(self.env.engine) as s:
            s.add(UserArticleState(user_id=self.env.ids[who], article_id=self.ids[name], **values))
            await s.commit()

    async def states(self, who="user"):
        async with AsyncSession(self.env.engine) as s:
            rows = (await s.scalars(select(UserArticleState).where(
                UserArticleState.user_id == self.env.ids[who]))).all()
        by_id = {v: k for k, v in self.ids.items()}
        return {by_id[r.article_id]: r for r in rows}


async def test_mark_read_is_a_bulk_mark_and_leaves_the_story(world):
    assert await world.changed("mark_read", "first", "first") == {"first"}
    states = await world.states()
    assert set(states) == {"first", "kept"}  # no row for the other story member
    first = states["first"]
    assert first.is_read and first.read_at and first.suppressed_at
    assert first.suppressed_by == "bulk"


async def test_mark_read_keeps_the_readers_own_read(world):
    await world.set_state("first", is_read=True, read_at=THEN)
    assert await world.changed("mark_read", "first") == set()
    first = (await world.states())["first"]
    assert (first.read_at, first.suppressed_at, first.suppressed_by) == (THEN, None, None)


async def test_mark_unread_clears_the_mark_and_leaves_the_story(world):
    # The mark a finished story leaves: the web would reopen it with the first one.
    await world.set_state("first", is_read=True, read_at=THEN)
    await world.set_state("second", is_read=True, read_at=THEN, suppressed_at=THEN,
                          suppressed_by="story")
    assert await world.changed("mark_unread", "first") == {"first"}
    states = await world.states()
    first = states["first"]
    assert (first.is_read, first.read_at, first.suppressed_at, first.suppressed_by) \
        == (False, None, None, None)
    assert states["second"].is_read


async def test_mark_unread_on_unread_changes_nothing(world):
    assert await world.changed("mark_unread", "first", "kept") == set()
    assert set(await world.states()) == {"kept"}


async def test_only_reachable_articles_change(world):
    # A stranger's article, a retention stub and an id that does not exist are left
    # out the same way; a starred one without a subscription is still the reader's.
    names = ("first", "kept", "foreign", "stub")
    assert await world.changed("mark_read", *names, extra=[2**62]) == {"first", "kept"}
    assert set(await world.states()) == {"first", "kept"}
    assert (await world.states())["kept"].is_starred
    assert await world.states("other") == {}


async def test_mark_unread_does_not_touch_others_or_stubs(world):
    await world.set_state("foreign", is_read=True, read_at=THEN)  # left from an old subscription
    await world.set_state("stub", is_read=True, read_at=THEN)
    await world.set_state("first", who="other", is_read=True, read_at=THEN)
    assert await world.changed("mark_unread", "first", "foreign", "stub") == set()
    states = await world.states()
    assert states["foreign"].is_read and states["stub"].is_read
    assert (await world.states("other"))["first"].is_read


@pytest.mark.parametrize("tool", ["mark_read", "mark_unread"])
async def test_read_scope_alone_cannot_write(world, tool):
    await world.set_state("first", is_read=tool == "mark_unread")
    res = await world.call(tool, "first", token="read")
    assert res.is_error and "read-only" in res.content[0].text
    assert (await world.states())["first"].is_read is (tool == "mark_unread")


@pytest.mark.parametrize("ids", [[], [0], [2**63], list(range(1, 102))])
async def test_bad_id_lists_are_refused(world, ids):
    res = await world.call("mark_read", extra=ids)
    assert res.is_error
    assert "Internal error" not in res.content[0].text


FLAGS = [("star", "unstar", "is_starred"), ("archive", "unarchive", "is_archived")]


@pytest.mark.parametrize("on, off, flag", FLAGS)
async def test_star_and_archive_set_the_flag_and_nothing_else(world, on, off, flag):
    await world.set_state("second", is_read=True, read_at=THEN, suppressed_at=THEN,
                          suppressed_by="bulk")
    names = ("first", "second", "foreign", "stub")
    assert await world.changed(on, *names, extra=[2**62]) == {"first", "second"}
    assert await world.changed(on, *names) == set()
    states = await world.states()
    assert set(states) == {"first", "second", "kept"}
    for name in ("first", "second"):
        s = states[name]
        assert getattr(s, flag) and s.is_starred != s.is_archived
        # No signal of the reader's interest, and no summary or extraction to pay for.
        assert not (s.user_starred or s.ever_starred or s.starred_at)
    assert not states["first"].is_read
    assert (states["second"].read_at, states["second"].suppressed_by) == (THEN, "bulk")
    async with AsyncSession(world.env.engine) as s:
        assert (await s.get(Article, world.ids["first"])).readable_status == "skipped"
    assert await world.states("other") == {}


@pytest.mark.parametrize("on, off, flag", FLAGS)
async def test_unstar_and_unarchive_keep_what_the_reader_did(world, on, off, flag):
    await world.set_state("first", **{flag: True}, user_starred=True, ever_starred=True,
                          starred_at=THEN, is_read=True, read_at=THEN)
    await world.set_state("first", who="other", **{flag: True})
    assert await world.changed(off, "first", "second") == {"first"}
    s = (await world.states())["first"]
    assert not getattr(s, flag)
    assert (s.user_starred, s.ever_starred, s.starred_at, s.read_at) == (True, True, THEN, THEN)
    assert getattr((await world.states("other"))["first"], flag)


async def test_the_last_thing_keeping_an_article_is_not_taken_off(world):
    # `kept` is starred and its feed is not subscribed.
    res = await world.call("unstar", "kept", "foreign")
    assert res.structured_content == {
        "changed_ids": [], "refused_ids": [world.ids["kept"]],
        "not_found_ids": [world.ids["foreign"]]}
    assert (await world.states())["kept"].is_starred

    assert await world.changed("archive", "kept") == {"kept"}
    assert await world.changed("unstar", "kept") == {"kept"}
    res = await world.call("unarchive", "kept")
    assert res.structured_content["refused_ids"] == [world.ids["kept"]]
    assert (await world.states())["kept"].is_archived


async def test_a_saved_article_can_lose_its_star(world):
    await world.set_state("foreign", is_starred=True, saved_at=THEN)
    assert await world.changed("unstar", "foreign") == {"foreign"}
    assert (await world.states())["foreign"].saved_at == THEN


@pytest.mark.parametrize("tool", ["star", "unstar", "archive", "unarchive"])
async def test_read_scope_cannot_star_or_archive(world, tool):
    await world.set_state("first", is_starred=tool == "unstar", is_archived=tool == "unarchive")
    res = await world.call(tool, "first", token="read")
    assert res.is_error and "read-only" in res.content[0].text
    s = (await world.states())["first"]
    assert (s.is_starred, s.is_archived) == (tool == "unstar", tool == "unarchive")


@pytest.mark.parametrize("tool, state", [
    ("mark_read", {"is_read": True, "read_at": THEN}), ("mark_unread", {}),
    ("star", {"is_starred": True}), ("unstar", {}),
    ("archive", {"is_archived": True}), ("unarchive", {}),
])
async def test_an_id_the_reader_lacks_is_told_from_one_already_done(world, tool, state):
    await world.set_state("first", **state)
    res = await world.call(tool, "first", "foreign", "foreign", "stub", extra=[2**62])
    out = res.structured_content
    assert out["changed_ids"] == [] and not out.get("refused_ids")
    assert out["not_found_ids"] == sorted([world.ids["foreign"], world.ids["stub"], 2**62])
