"""Search sort + status filter for the article listing.

`list_articles(q=..., sort_order=..., read_status=...)` powers the search modal:
- sort_order "newest"/"oldest" overrides the default relevance (ts_rank) ordering;
- read_status "unread"/"read" restricts by read state ("all"/None = no filter).

Each test uses a unique nonsense token in the article titles so the full-text
match only ever hits the rows created here, never other dev-DB articles.

Runs against the real (dev) database inside a transaction that is always rolled
back. Skips automatically if the DB is unreachable.
"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.config import settings as app_settings
from app.models.article import Article, UserArticleState
from app.models.feed import Feed, UserFeed
from app.models.user import User
from app.services.article import list_articles

NOW = datetime.now(timezone.utc)


@pytest_asyncio.fixture
async def pg():
    engine = create_async_engine(app_settings.database_url)
    try:
        conn = await engine.connect()
    except Exception as exc:
        await engine.dispose()
        from tests.conftest import db_unreachable
        db_unreachable(exc)
    trans = await conn.begin()
    session = AsyncSession(bind=conn, expire_on_commit=False)
    try:
        yield session
    finally:
        await session.close()
        await trans.rollback()
        await conn.close()
        await engine.dispose()


async def _art(session, feed, *, title, published_at) -> Article:
    u = uuid.uuid4().hex
    a = Article(
        feed_id=feed.id, guid=u, guid_hash=u, title=title,
        content="<p>body</p>", readable_status="pending",
        published_at=published_at, fetched_at=published_at,
    )
    session.add(a)
    await session.flush()
    return a


async def _setup(session):
    """One user/feed; two matching articles: an older unread + a newer read one."""
    u = uuid.uuid4().hex[:12]
    user = User(email=f"search_{u}@test.invalid", password_hash="x", display_name="t")
    session.add(user)
    await session.flush()
    feed = Feed(feed_url=f"https://ex.invalid/{u}.xml", title="t", subscriber_count=1)
    session.add(feed)
    await session.flush()
    session.add(UserFeed(user_id=user.id, feed_id=feed.id))
    await session.flush()

    token = "zsearchtok" + uuid.uuid4().hex[:10]
    older = await _art(session, feed, title=f"{token} alpha", published_at=NOW - timedelta(hours=2))
    newer = await _art(session, feed, title=f"{token} beta", published_at=NOW - timedelta(hours=1))
    # Mark the newer one read.
    session.add(UserArticleState(user_id=user.id, article_id=newer.id, is_read=True))
    await session.flush()
    return user, token, older, newer


async def _search(session, user, token, **kw):
    return await list_articles(user=user, db=session, q=token, limit=100, **kw)


async def test_status_all_returns_both(pg):
    user, token, older, newer = await _setup(pg)
    ids = {i.id for i in await _search(pg, user, token)}
    assert ids == {older.id, newer.id}


async def test_status_unread_excludes_read(pg):
    user, token, older, newer = await _setup(pg)
    ids = {i.id for i in await _search(pg, user, token, read_status="unread")}
    assert ids == {older.id}


async def test_status_read_only(pg):
    user, token, older, newer = await _setup(pg)
    ids = {i.id for i in await _search(pg, user, token, read_status="read")}
    assert ids == {newer.id}


async def test_sort_newest_first(pg):
    user, token, older, newer = await _setup(pg)
    ids = [i.id for i in await _search(pg, user, token, sort_order="newest")]
    assert ids == [newer.id, older.id]


async def test_sort_oldest_first(pg):
    user, token, older, newer = await _setup(pg)
    ids = [i.id for i in await _search(pg, user, token, sort_order="oldest")]
    assert ids == [older.id, newer.id]


async def test_relevance_ranks_a_capped_number_and_pages_through_the_rest(pg, monkeypatch):
    """An old title match makes the cut before newer body matches; matches past the
    cut follow by date; paging meets each article once."""
    monkeypatch.setattr("app.services.article.MAX_RANKED_MATCHES", 2)
    user, token, older, newer = await _setup(pg)
    feed = await pg.get(Feed, older.feed_id)
    body = []
    for hours in (3, 2, 1):  # newer than both title matches
        a = await _art(pg, feed, title="plain", published_at=NOW + timedelta(hours=hours))
        a.content = f"<p>{token}</p>"
        body.append(a)
    await pg.flush()

    want = [newer.id, older.id, *(a.id for a in body)]
    rows = await _search(pg, user, token, sort_order="relevance")
    assert [r.id for r in rows] == want
    assert [r.sort_key is None for r in rows] == [False, False, True, True, True]

    seen, cursor = [], {}
    while page := await list_articles(user=user, db=pg, q=token, sort_order="relevance",
                                      limit=1, **cursor):
        assert len(seen) < len(want)
        seen.append(page[0].id)
        cursor = dict(cursor_ts=page[0].sort_ts, cursor_id=page[0].id,
                      cursor_key=page[0].sort_key)
    assert seen == want


async def test_marking_read_between_pages_skips_nothing(pg, monkeypatch):
    monkeypatch.setattr("app.services.article.MAX_RANKED_MATCHES", 4)
    user, token, older, _ = await _setup(pg)
    feed = await pg.get(Feed, older.feed_id)
    want = {older.id}
    for i in range(12):  # the older the article, the higher its rank
        a = await _art(pg, feed, title="plain", published_at=NOW - timedelta(days=i + 1))
        a.content = f"<p>{f'{token} ' * (i + 1)}</p>"
        want.add(a.id)
    await pg.flush()

    seen, cursor = [], {}
    while page := await list_articles(user=user, db=pg, q=token, sort_order="relevance",
                                      unread_only=True, limit=2, **cursor):
        assert len(seen) < len(want)
        seen += [r.id for r in page]
        pg.add_all(UserArticleState(user_id=user.id, article_id=r.id, is_read=True) for r in page)
        await pg.flush()
        cursor = dict(cursor_ts=page[-1].sort_ts, cursor_id=page[-1].id,
                      cursor_key=page[-1].sort_key)
    assert len(seen) == len(want) and set(seen) == want


@pytest.mark.parametrize("query", ["{t} other", "{t} -absent", '{t} -"absent words"', '"{t} other"'])
async def test_ranked_matches_are_picked_by_any_wanted_word_in_the_title(pg, monkeypatch, query):
    """Of two matches past the cut, a title with a wanted word beats a shorter, newer
    title without one; with no such word the newer one is picked."""
    monkeypatch.setattr("app.services.article.MAX_RANKED_MATCHES", 1)
    user, token, older, newer = await _setup(pg)
    feed = await pg.get(Feed, older.feed_id)
    await pg.delete(older)
    newer.title = f"a rather long title with {token} in it"
    newer.content = f"<p>{token} other</p>"
    plain = []
    for hours, title in ((1, "short"), (2, "a much longer title than the other one")):
        a = await _art(pg, feed, title=title, published_at=NOW + timedelta(hours=hours))
        a.content = f"<p>{token} other</p>"
        plain.append(a)
    await pg.flush()
    q = query.format(t=token)
    rows = await _search(pg, user, q, sort_order="relevance")
    assert [r.id for r in rows if r.sort_key is not None] == [newer.id]

    newer.title = "nothing here"
    newer.content = "<p>nothing</p>"
    await pg.flush()
    rows = await _search(pg, user, q, sort_order="relevance")
    assert [r.id for r in rows] == [plain[1].id, plain[0].id]
    assert rows[0].sort_key is not None and rows[1].sort_key is None


async def test_a_search_that_only_excludes_sorts_by_date(pg):
    user, token, older, newer = await _setup(pg)
    rows = await _search(pg, user, "-absentword -another", sort_order="relevance")
    assert [r.id for r in rows] == [newer.id, older.id]
    assert all(r.sort_key is None for r in rows)
    assert [r.id for r in await _search(pg, user, "-alpha", sort_order="relevance")] == [newer.id]


async def test_a_nul_in_the_query_is_ignored(pg):
    user, token, older, newer = await _setup(pg)
    assert len(await _search(pg, user, f"{token}\x00")) == 2
    assert await _search(pg, user, "\x00") == []
