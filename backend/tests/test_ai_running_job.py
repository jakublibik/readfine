"""What a reader does while a model call is still running: clears the chat, sends
another message, takes the star off. Real (dev) database.

The chat tests run in one rolled-back transaction and act from inside the stubbed model
call. The lock tests need two connections, so they commit rows and delete them again.
"""
import asyncio
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.config import settings as app_settings
from app.models.article import Article, ArticleAiChat, ArticleAiJob
from app.models.feed import Feed, UserFeed
from app.models.user import User, UserSettings
from app.routers.web.app import ai
from app.routers.web.app import articles as routes
from app.services.feed import unsubscribe
from tests.test_star_summary_wait import _request
from tests.test_translation import _feed, _reader, _subscribe, pg  # noqa: F401


# ── Chat ──────────────────────────────────────────────────────────────────────

@pytest.fixture
def chat(pg):
    """Send a message; *meanwhile* runs while the model is answering it."""
    async def send(user, article, message, meanwhile=None):
        async def model(messages, *_args):
            if meanwhile:
                await meanwhile()
            return f"re: {message}", 1, 1

        settings = await pg.scalar(select(UserSettings).where(UserSettings.user_id == user.id))
        with patch("app.services.ai_service.chat_with_article", new=model), \
                patch("app.services.ai_service.get_ai_client",
                      new=AsyncMock(return_value=(MagicMock(), "anthropic", "m"))):
            return await ai._article_chat_reply_in(pg, user.id, article, settings, message, False)
    return send


async def _stored(pg, user, article) -> ArticleAiChat:
    return await pg.scalar(
        select(ArticleAiChat)
        .where(ArticleAiChat.user_id == user.id, ArticleAiChat.article_id == article.id)
        .execution_options(populate_existing=True))


async def _article(pg):
    _, (article,) = await _feed(pg, ["Headline"])
    return await _reader(pg), article


def _contents(row):
    return [m["content"] for m in row.messages]


@pytest.mark.parametrize("earlier", [False, True])
async def test_a_message_sent_meanwhile_is_kept(pg, chat, earlier):
    user, article = await _article(pg)
    if earlier:
        await chat(user, article, "old")

    html = await chat(user, article, "slow",
                      meanwhile=lambda: chat(user, article, "quick"))

    row = await _stored(pg, user, article)
    expected = ["quick", "re: quick", "slow", "re: slow"]
    assert _contents(row) == (["old", "re: old"] if earlier else []) + expected
    assert row.total_input_tokens == (3 if earlier else 2)
    assert "re: quick" in html and "re: slow" in html


@pytest.mark.parametrize("earlier", [False, True])
async def test_a_late_answer_does_not_undo_clear(pg, chat, earlier):
    user, article = await _article(pg)
    if earlier:
        await chat(user, article, "old")

    html = await chat(user, article, "slow",
                      meanwhile=lambda: ai.htmx_ai_chat_clear(article.id, user, pg))

    row = await _stored(pg, user, article)
    assert row.messages == []
    assert row.total_input_tokens == (2 if earlier else 1)
    assert "re: slow" not in html


async def test_a_cleared_chat_can_go_on(pg, chat):
    user, article = await _article(pg)
    await chat(user, article, "old")
    await ai.htmx_ai_chat_clear(article.id, user, pg)
    await chat(user, article, "new")
    assert _contents(await _stored(pg, user, article)) == ["new", "re: new"]


# ── Running summary job ───────────────────────────────────────────────────────

@pytest_asyncio.fixture
async def running():
    """Two articles with a pending summary job, the first one locked by its run."""
    engine = create_async_engine(app_settings.database_url)
    try:
        conn = await engine.connect()
    except Exception as exc:
        await engine.dispose()
        from tests.conftest import db_unreachable
        db_unreachable(exc)
    await conn.close()

    ids = {}
    try:
        async with AsyncSession(engine, expire_on_commit=False) as db:
            u = uuid.uuid4().hex[:12]
            user = User(email=f"run_{u}@test.invalid", password_hash="x", display_name="t")
            other = User(email=f"run2_{u}@test.invalid", password_hash="x", display_name="t")
            # Paused, so a dev server running beside the tests leaves it alone.
            feed = Feed(feed_url=f"https://ex.invalid/{u}.xml", title="t",
                        subscriber_count=2, status="paused")
            db.add_all([user, other, feed])
            await db.flush()
            ids.update(users=[user.id, other.id], feed=feed.id)
            articles = [
                Article(feed_id=feed.id, guid=g, guid_hash=g, title="t", content="b",
                        fetched_at=datetime.now(timezone.utc))
                for g in (uuid.uuid4().hex, uuid.uuid4().hex)
            ]
            subscription = UserFeed(user_id=user.id, feed_id=feed.id)
            db.add_all([*articles, subscription, UserFeed(user_id=other.id, feed_id=feed.id)])
            await db.flush()
            db.add_all([
                # Far in the future, for the same reason as the paused feed.
                ArticleAiJob(article_id=a.id, user_id=user.id, operation="summary",
                             status="pending", next_retry_at=datetime(2999, 1, 1, tzinfo=timezone.utc))
                for a in articles
            ])
            await db.commit()

        async with AsyncSession(engine) as runner, AsyncSession(engine, expire_on_commit=False) as db:
            await runner.scalar(
                select(ArticleAiJob).where(ArticleAiJob.article_id == articles[0].id)
                .with_for_update())
            # Waiting for the lock fails the test instead of hanging it.
            await db.execute(text("SET lock_timeout = '2s'"))
            await db.commit()
            yield db, user, articles, subscription
            await db.rollback()
            await db.execute(text("RESET lock_timeout"))
            await runner.rollback()
    finally:
        if ids:
            async with AsyncSession(engine) as db:
                await db.execute(delete(Article).where(Article.feed_id == ids["feed"]))
                await db.execute(delete(UserFeed).where(UserFeed.feed_id == ids["feed"]))
                await db.execute(delete(Feed).where(Feed.id == ids["feed"]))
                await db.execute(delete(User).where(User.id.in_(ids["users"])))
                await db.commit()
        await engine.dispose()


async def _jobs_left(db, user) -> set[int]:
    return set(await db.scalars(
        select(ArticleAiJob.article_id).where(ArticleAiJob.user_id == user.id)))


async def test_unstar_does_not_wait_for_a_running_summary(running):
    db, user, (busy, idle), _ = running
    for article in (busy, idle):
        for _ in range(2):  # star, then unstar
            await asyncio.wait_for(
                routes.htmx_toggle_star(article.id, _request(), user, db), 10)
    assert await _jobs_left(db, user) == {busy.id}


async def test_unsubscribe_does_not_wait_for_a_running_summary(running):
    db, user, (busy, idle), subscription = running
    await asyncio.wait_for(unsubscribe(user, subscription.id, db), 10)
    await db.commit()
    assert await _jobs_left(db, user) == {busy.id}
