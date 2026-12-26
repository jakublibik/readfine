"""mark_read and mark_unread over MCP: only the listed articles the reader can reach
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
