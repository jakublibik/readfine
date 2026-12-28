"""On-demand AI over a single article (summary, context) and the chat panels
(per-article and general)."""
import asyncio
import html as html_module
import json
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user
from app.config import settings as app_settings_config
from app.database import get_db
from app.models.article import Article, ArticleAiChat, ArticleAiJob, UserArticleState
from app.models.user import User, UserSettings
from app.rate_limit import limiter
from app.services import ai_handoff
from app.services.ai_jobs import (
    ON_DEMAND_MIN_CHARS, ai_enabled_globally, normalize_content, normalize_text,
)
from app.services.article import add_article_access_joins, article_access_predicate
from app.templating import templates
from app.services.ai_service import describe_ai_error
from app.utils.background import spawn_background

router = APIRouter(tags=["web-app"])


async def _get_article_access(user: User, article_id: int, db: AsyncSession):
    """Return Article ORM object if user has access, else None."""
    stmt = add_article_access_joins(select(Article), user.id).where(
        Article.id == article_id, article_access_predicate()
    )
    return (await db.execute(stmt)).scalar_one_or_none()


def _ai_macros():
    """Macro module for the AI result blocks — the same source article_detail.html
    renders from, so a generated block matches how a stored one is drawn."""
    return templates.env.get_template("app/partials/ai_blocks.html").module


def _ai_summary_block(article_id: int, summary: str, truncated: bool = False) -> str:
    return str(_ai_macros().ai_summary(article_id, summary, truncated))


def _ai_context_block(article_id: int, context: str, truncated: bool = False) -> str:
    return str(_ai_macros().ai_context(article_id, context, truncated))


_CHAT_MAX_MESSAGES = 10  # 5 user + 5 assistant turns
_CHAT_MAX_MESSAGE_CHARS = 2000  # what the user types, in both chats
# The general chat's history comes back from the client. A reply is longer than a
# question, so this is a ceiling against a hand-made request, not a limit on answers.
_CHAT_MAX_HISTORY_ITEM_CHARS = 20000


def _parse_chat_history(raw: str) -> list[dict]:
    """The general chat's history from the form, reduced to what a real one holds:
    user and assistant turns with string content. Anything else (a "system" turn, a
    non-dict, a missing field) is dropped rather than passed to the provider."""
    try:
        items = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return []
    if not isinstance(items, list):
        return []
    return [
        {"role": m["role"], "content": m["content"][:_CHAT_MAX_HISTORY_ITEM_CHARS]}
        for m in items
        if isinstance(m, dict)
        and m.get("role") in ("user", "assistant")
        and isinstance(m.get("content"), str)
    ]


async def _chat_row(user_id: int, article_id: int, db: AsyncSession) -> ArticleAiChat:
    """The reader's chat over the article, created if there is none, locked and freshly
    read. Hold it only to write: a model call can take minutes, and another message or
    a Clear may come in meanwhile."""
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    await db.execute(
        pg_insert(ArticleAiChat)
        .values(user_id=user_id, article_id=article_id, messages=[],
                updated_at=datetime.now(timezone.utc))
        .on_conflict_do_nothing(index_elements=["user_id", "article_id"])
    )
    return await db.scalar(
        select(ArticleAiChat).where(
            ArticleAiChat.user_id == user_id,
            ArticleAiChat.article_id == article_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def _add_exchange(chat: ArticleAiChat, question: str, answer: str) -> None:
    """Append one question and answer to what the chat holds now."""
    chat.messages = [  # reassigned, or SQLAlchemy misses the JSONB change
        *(chat.messages or []),
        {"role": "user", "content": question},
        {"role": "assistant", "content": answer},
    ][-_CHAT_MAX_MESSAGES:]


def _chat_macros():
    """Macro module for the chat panel — the same source article_detail.html and
    main.html draw the panel from, so sending a message can't reshape it."""
    return templates.env.get_template("app/partials/chat.html").module


def _render_chat_area(article_id: int, messages: list[dict],
                      include_article: bool = True,
                      error: str = "",
                      article_title: str = "") -> str:
    return str(_chat_macros().chat_area(
        article_id, messages, include_article, error, article_title
    ))


def _render_general_chat_area(messages: list[dict], error: str = "") -> str:
    return str(_chat_macros().general_chat_area(messages, error))


def _ai_spinner(target_id: str, poll_url: str) -> str:
    return str(_ai_macros().ai_spinner(target_id, poll_url, "Generating summary…"))


async def _require_quality_ai_for_article(
    user: User, article_id: int, db: AsyncSession, *, target_id: str, too_short_label: str
):
    """Shared guard for on-demand AI (summary / context): AI enabled globally, a
    quality model configured, the article accessible, and its content long enough.

    Both buttons gate on ``ON_DEMAND_MIN_CHARS``, not on the user's minimum
    length: that setting is aimed at the automatic pipeline. Context would be the
    worse fit of the two anyway, since it supplies what an article leaves out and
    so earns its keep on exactly the short pieces the setting turns away.

    Returns an error ``HTMLResponse`` (rendered into ``target_id``) on any failed
    check, or ``(article, settings, content_text)`` on success.
    """
    def _note(text: str) -> HTMLResponse:
        return HTMLResponse(f'<div id="{target_id}" class="text-xs text-gray-400 py-1">{text}</div>')

    if not await ai_enabled_globally(db):
        return _note("AI is disabled.")

    settings = await db.scalar(select(UserSettings).where(UserSettings.user_id == user.id))
    if not settings or not settings.ai_quality_provider or not settings.ai_quality_model:
        return _note("Main AI model not configured.")

    article = await _get_article_access(user, article_id, db)
    if not article:
        return HTMLResponse("", status_code=404)

    # Measured on the full text, truncated only on the way to the model, so this
    # gate agrees with enqueue whatever the content limit is.
    full_text = normalize_text(article.title, article.readable_content or article.content)
    if len(full_text) < ON_DEMAND_MIN_CHARS:
        return _note(
            f"Article is too short for {too_short_label} "
            f"(minimum {ON_DEMAND_MIN_CHARS} characters)."
        )

    return article, settings, full_text[:settings.ai_content_limit]


def _job_session() -> AsyncSession:
    """A session for work that outlives the request, whose own is closed by then."""
    import app.database as database
    return database.async_session_factory()


@router.get("/htmx/ai-jobs/{job_id}")
async def htmx_ai_job(job_id: str, user: User = Depends(get_current_user)) -> Response:
    """Poll for an answer that outran its request (see ``ai_handoff``)."""
    try:
        html = ai_handoff.collect(job_id, user.id)
    except ai_handoff.JobGone:
        return Response(status_code=410)
    if html is None:
        return Response(status_code=204)  # htmx swaps nothing and asks again
    return HTMLResponse(html)


async def _chat_answer(user_id: int, work, *, area_id: str, messages_id: str,
                       post_url: str) -> HTMLResponse:
    """The chat area with the reply, or a hidden poller for it.

    The poller goes in front of the messages and leaves the rest of the panel alone:
    the reader's message and the typing dots are already there, drawn by the page.
    """
    html, job_id = await ai_handoff.run_or_hand_over(user_id, work, name=f"ai-chat-{user_id}")
    if html is not None:
        return HTMLResponse(html)
    return HTMLResponse(
        f'<div hidden data-ai-poll data-chat-post="{post_url}" hx-get="/htmx/ai-jobs/{job_id}" '
        f'hx-trigger="every 3s" hx-target="#{area_id}" hx-swap="outerHTML"></div>',
        headers={"HX-Retarget": f"#{messages_id}", "HX-Reswap": "afterbegin"},
    )


# How long the Summarize request waits for the model before it hands over to the poll.
# Most summaries are done by then and show up without the poll's delay. Well under the
# 60 s nginx gives a request, which slower models run past.
_SUMMARY_WAIT_SECONDS = 20


async def _summary_on_demand_bg(article_id: int, user_id: int) -> tuple[str | None, bool, str | None]:
    """The summary run in a session of its own, so it outlives the request."""
    from app.services.ai_summary_service import run_summary_on_demand
    async with _job_session() as db:
        article = await db.get(Article, article_id)
        if article is None:
            return None, False, "The article no longer exists."
        return await run_summary_on_demand(article, user_id, db)


@router.post("/htmx/articles/{article_id}/ai-summary", response_class=HTMLResponse)
@limiter.limit(app_settings_config.rate_limit_ai_summary)
async def htmx_ai_summary_trigger(
    article_id: int,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """On-demand: start the summary, return it if it is quick, else a polling spinner."""
    guard = await _require_quality_ai_for_article(
        user, article_id, db, target_id=f"ai-summary-{article_id}", too_short_label="a summary"
    )
    if isinstance(guard, HTMLResponse):
        return guard
    # Gives the connection back to the pool for the wait.
    await db.commit()

    task = spawn_background(
        _summary_on_demand_bg(article_id, user.id), name=f"summary-{article_id}"
    )
    # Not wait_for: that would cancel the run, and a paid call with it.
    await asyncio.wait({task}, timeout=_SUMMARY_WAIT_SECONDS)
    summary, truncated, error = task.result() if task.done() else (None, False, None)
    if summary is None and error is None:
        return HTMLResponse(
            _ai_spinner(f"ai-summary-{article_id}", f"/htmx/articles/{article_id}/ai-summary/poll")
        )
    if summary is None:
        msg = html_module.escape(error)
        return HTMLResponse(
            f'<div id="ai-summary-{article_id}" class="text-xs text-red-500 py-1">Summary failed: {msg}</div>'
        )
    return HTMLResponse(_ai_summary_block(article_id, summary, truncated))


@router.get("/htmx/articles/{article_id}/ai-summary/poll", response_class=HTMLResponse)
async def htmx_ai_summary_poll(
    article_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Poll summary job status and return final block or keep spinner."""
    job = await db.scalar(
        select(ArticleAiJob).where(
            ArticleAiJob.article_id == article_id,
            ArticleAiJob.user_id == user.id,
            ArticleAiJob.operation == "summary",
        )
    )

    if job is None:
        # No job (never queued, or cancelled by unstarring) — stop polling instead
        # of spinning forever on a summary that is not coming.
        return HTMLResponse(f'<div id="ai-summary-{article_id}"></div>')

    if job.status == "pending":
        from app.services.ai_summary_service import AWAITS_READABLE, awaits_readable
        if job.job_params == AWAITS_READABLE:
            article = await db.get(Article, article_id)
            if article is not None and awaits_readable(article):
                # Not being generated yet. The readable poll brings the spinner back.
                return HTMLResponse(f'<div id="ai-summary-{article_id}"></div>')
        if job.next_retry_at and job.next_retry_at > datetime.now(timezone.utc):
            # The attempt failed and the next one is minutes to hours away.
            msg = html_module.escape((job.error_message or "Unknown error")[:120])
            return HTMLResponse(
                f'<div id="ai-summary-{article_id}" class="text-xs text-red-500 py-1">'
                f'Summary failed, it will be tried again later: {msg}</div>'
            )
        return HTMLResponse(_ai_spinner(f"ai-summary-{article_id}", f"/htmx/articles/{article_id}/ai-summary/poll"))

    if job.status == "failed":
        msg = html_module.escape((job.error_message or "Unknown error")[:120])
        return HTMLResponse(
            f'<div id="ai-summary-{article_id}" class="text-xs text-red-500 py-1">Summary failed: {msg}</div>'
        )

    if job.status == "skipped":
        # Without this the spinner would be replaced by an empty div: the branch
        # below finds no stored summary and says nothing about why. Length is not
        # among the reasons a queued job is skipped, only a model that is no
        # longer there when its turn comes.
        return HTMLResponse(
            f'<div id="ai-summary-{article_id}" class="text-xs text-gray-400 py-1">'
            f'Summary was skipped. Check that a main AI model is configured.</div>'
        )

    state = await db.scalar(
        select(UserArticleState).where(
            UserArticleState.user_id == user.id,
            UserArticleState.article_id == article_id,
        )
    )
    if state and state.ai_summary:
        return HTMLResponse(
            _ai_summary_block(article_id, state.ai_summary, state.ai_summary_truncated)
        )

    return HTMLResponse(f'<div id="ai-summary-{article_id}"></div>')


@router.post("/htmx/articles/{article_id}/ai-context", response_class=HTMLResponse)
@limiter.limit(app_settings_config.rate_limit_ai_context)
async def htmx_ai_context_trigger(
    article_id: int,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """On-demand: generate the context, return it if it is quick, else a polling spinner."""
    guard = await _require_quality_ai_for_article(
        user, article_id, db, target_id=f"ai-context-{article_id}",
        too_short_label="context generation",
    )
    if isinstance(guard, HTMLResponse):
        return guard
    article, settings, content_text = guard

    form = await request.form()
    focus = (form.get("focus") or "").strip() or None
    await db.commit()  # gives the connection back to the pool for the wait

    html, job_id = await ai_handoff.run_or_hand_over(
        user.id, _generate_context(user.id, article, settings, content_text, focus),
        name=f"ai-context-{article_id}",
    )
    if html is not None:
        return HTMLResponse(html)
    return HTMLResponse(
        f'<div id="ai-context-{article_id}" data-ai-poll hx-get="/htmx/ai-jobs/{job_id}" '
        f'hx-trigger="every 3s" hx-swap="outerHTML" '
        f'class="flex items-center gap-2 text-sm text-gray-500 py-2">'
        f'{_ai_macros().spinner_svg()}Generating context…</div>'
    )


async def _generate_context(
    user_id: int, article: Article, settings: UserSettings, content_text: str, focus: str | None
) -> str:
    """Call the model, store the context and return its block (or the error line)."""
    async with _job_session() as db:
        return await _generate_context_in(db, user_id, article, settings, content_text, focus)


async def _generate_context_in(
    db: AsyncSession, user_id: int, article: Article, settings: UserSettings,
    content_text: str, focus: str | None,
) -> str:
    article_id = article.id
    from app.services.ai_service import ai_client, get_article_context
    from app.services.translation_service import output_language
    language = await output_language(settings, article.feed_id, db)
    async with ai_client(user_id, "quality", db) as (client, provider, model):
        if client is None:
            return (
                f'<div id="ai-context-{article_id}" class="text-xs text-gray-400 py-1">Main AI model not configured.</div>'
            )

        try:
            answer = await get_article_context(
                content_text, client, provider, model,
                base_prompt=settings.ai_context_prompt,
                focus=focus,
                language=language,
            )
        except Exception as exc:
            msg = html_module.escape(describe_ai_error(exc)[:200])
            return (
                f'<div id="ai-context-{article_id}" class="text-xs text-red-500 py-1">Context failed: {msg}</div>'
            )

    now = datetime.now(timezone.utc)
    state = await db.scalar(
        select(UserArticleState).where(
            UserArticleState.user_id == user_id,
            UserArticleState.article_id == article_id,
        )
    )
    if state is None:
        state = UserArticleState(user_id=user_id, article_id=article_id)
        db.add(state)
    state.ai_context = answer.text
    state.ai_context_truncated = answer.truncated

    from sqlalchemy.dialects.postgresql import insert as pg_insert
    await db.execute(
        pg_insert(ArticleAiJob).values(
            article_id=article_id,
            user_id=user_id,
            operation="context",
            status="success",
            provider=provider,
            model=model,
            input_tokens=answer.input_tokens,
            output_tokens=answer.output_tokens,
            processed_at=now,
        ).on_conflict_do_update(
            index_elements=["article_id", "user_id", "operation"],
            set_={
                "status": "success",
                "provider": provider,
                "model": model,
                "input_tokens": answer.input_tokens,
                "output_tokens": answer.output_tokens,
                "processed_at": now,
            },
        )
    )
    await db.commit()

    return _ai_context_block(article_id, answer.text, answer.truncated)


def _ai_chat_error_message(exc: Exception) -> str:
    """The chat's error line for a failed AI call."""
    return f"Chat failed: {describe_ai_error(exc)}"


@router.post("/htmx/ai-chat", response_class=HTMLResponse)
@limiter.limit(app_settings_config.rate_limit_ai_chat)
async def htmx_general_ai_chat(
    request: Request,
    message: str = Form(...),
    include_article: str = Form(""),
    history: str = Form("[]"),
    article_id: str = Form(""),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    ai_on = await ai_enabled_globally(db)
    if not ai_on:
        return HTMLResponse(
            f'<div id="general-chat-area" '
            f'class="flex-1 overflow-hidden flex flex-col px-2 sm:px-4 py-3">'
            f'<p class="text-xs text-gray-400 py-2">AI is disabled.</p></div>'
        )

    settings = await db.scalar(select(UserSettings).where(UserSettings.user_id == user.id))
    if not settings or not settings.ai_quality_provider or not settings.ai_quality_model:
        return HTMLResponse(
            f'<div id="general-chat-area" '
            f'class="flex-1 overflow-hidden flex flex-col px-2 sm:px-4 py-3">'
            f'<p class="text-xs text-gray-400 py-2">Main AI model not configured.</p></div>'
        )
    if not getattr(settings, 'ai_chat_enabled', False):
        return HTMLResponse("", status_code=403)

    msg_text = message.strip()[:_CHAT_MAX_MESSAGE_CHARS]
    if not msg_text:
        return HTMLResponse("", status_code=400)

    current_messages = _parse_chat_history(history)

    current_messages.append({"role": "user", "content": msg_text})
    if len(current_messages) > _CHAT_MAX_MESSAGES:
        current_messages = current_messages[-_CHAT_MAX_MESSAGES:]

    use_article = (include_article == "on")

    article_ctx = None
    art_id: int | None = None
    article = None
    if use_article and article_id.strip().isdigit():
        art_id = int(article_id)
        article = await _get_article_access(user, art_id, db)
        if article:
            article_ctx = normalize_content(
                article.title,
                article.readable_content or article.content,
                settings.ai_content_limit,
            )

    await db.commit()  # gives the connection back to the pool for the wait

    return await _chat_answer(
        user.id, _general_chat_reply(
            user.id, current_messages, msg_text, article_ctx,
            art_id if article else None,
        ),
        area_id="general-chat-area", messages_id="general-chat-messages",
        post_url="/htmx/ai-chat",
    )


async def _general_chat_reply(
    user_id: int, current_messages: list[dict], msg_text: str,
    article_ctx: str | None, art_id: int | None,
) -> str:
    """Ask the model, store the exchange and return the chat area."""
    async with _job_session() as db:
        return await _general_chat_reply_in(
            db, user_id, current_messages, msg_text, article_ctx, art_id)


async def _general_chat_reply_in(
    db: AsyncSession, user_id: int, current_messages: list[dict], msg_text: str,
    article_ctx: str | None, art_id: int | None,
) -> str:
    tier = "quality"
    from app.services.ai_service import ai_client, chat_with_article
    async with ai_client(user_id, tier, db) as (client, provider, model):
        if client is None:
            return _render_general_chat_area(
                current_messages[:-1], error="Main AI model not configured.",
            )

        try:
            response_text, in_tok, out_tok = await chat_with_article(current_messages, article_ctx, client, provider, model)
        except Exception as exc:
            return _render_general_chat_area(current_messages[:-1], error=_ai_chat_error_message(exc))

    current_messages.append({"role": "assistant", "content": response_text})
    if len(current_messages) > _CHAT_MAX_MESSAGES:
        current_messages = current_messages[-_CHAT_MAX_MESSAGES:]

    if art_id is not None:
        chat_record = await _chat_row(user_id, art_id, db)
        _add_exchange(chat_record, msg_text, response_text)
        chat_record.total_input_tokens = (chat_record.total_input_tokens or 0) + in_tok
        chat_record.total_output_tokens = (chat_record.total_output_tokens or 0) + out_tok
        chat_record.updated_at = datetime.now(timezone.utc)
    else:
        from app.models.article import GeneralChatLog
        db.add(GeneralChatLog(user_id=user_id, input_tokens=in_tok, output_tokens=out_tok))
    await db.commit()

    return _render_general_chat_area(current_messages)


@router.delete("/htmx/ai-chat", response_class=HTMLResponse)
async def htmx_general_ai_chat_clear(
    user: User = Depends(get_current_user),
):
    return HTMLResponse(_render_general_chat_area([]))


@router.post("/htmx/articles/{article_id}/ai-chat", response_class=HTMLResponse)
@limiter.limit(app_settings_config.rate_limit_ai_chat)
async def htmx_ai_chat(
    article_id: int,
    request: Request,
    message: str = Form(...),
    include_article: str = Form(""),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    ai_on = await ai_enabled_globally(db)
    if not ai_on:
        return HTMLResponse(
            f'<div id="chat-area-{article_id}" '
            f'class="flex-1 overflow-hidden flex flex-col px-2 sm:px-4 py-3">'
            f'<p class="text-xs text-gray-400 py-2">AI is disabled.</p></div>'
        )

    settings = await db.scalar(select(UserSettings).where(UserSettings.user_id == user.id))
    if not settings or not settings.ai_quality_provider or not settings.ai_quality_model:
        return HTMLResponse(
            f'<div id="chat-area-{article_id}" '
            f'class="flex-1 overflow-hidden flex flex-col px-2 sm:px-4 py-3">'
            f'<p class="text-xs text-gray-400 py-2">Main AI model not configured.</p></div>'
        )
    if not getattr(settings, 'ai_chat_enabled', False):
        return HTMLResponse("", status_code=403)

    msg_text = message.strip()[:_CHAT_MAX_MESSAGE_CHARS]
    if not msg_text:
        return HTMLResponse("", status_code=400)

    article = await _get_article_access(user, article_id, db)
    if not article:
        return HTMLResponse("", status_code=404)

    await db.commit()  # gives the connection back to the pool for the wait

    return await _chat_answer(
        user.id, _article_chat_reply(
            user.id, article, settings, msg_text, include_article == "on",
        ),
        area_id=f"chat-area-{article_id}", messages_id=f"chat-messages-{article_id}",
        post_url=f"/htmx/articles/{article_id}/ai-chat",
    )


async def _article_chat_reply(
    user_id: int, article: Article, settings: UserSettings, msg_text: str, use_article: bool
) -> str:
    """Ask the model, store the exchange and return the chat area."""
    async with _job_session() as db:
        return await _article_chat_reply_in(db, user_id, article, settings, msg_text, use_article)


async def _article_chat_reply_in(
    db: AsyncSession, user_id: int, article: Article, settings: UserSettings,
    msg_text: str, use_article: bool,
) -> str:
    article_id = article.id
    # Committed before the model call, which releases the lock and lets a Clear during
    # the first answer find a row to mark.
    chat = await _chat_row(user_id, article_id, db)
    await db.commit()
    seen_at = chat.updated_at

    current_messages: list[dict] = list(chat.messages or [])
    current_messages.append({"role": "user", "content": msg_text})

    tier = "quality"

    article_ctx = None
    if use_article:
        article_ctx = normalize_content(article.title, article.readable_content or article.content, settings.ai_content_limit)

    from app.services.ai_service import ai_client, chat_with_article
    title = article.title or ""
    async with ai_client(user_id, tier, db) as (client, provider, model):
        if client is None:
            return _render_chat_area(
                article_id, current_messages[:-1], use_article,
                error="Main AI model not configured.",
                article_title=title,
            )

        try:
            response_text, in_tok, out_tok = await chat_with_article(current_messages, article_ctx, client, provider, model)
        except Exception as exc:
            return _render_chat_area(
                article_id, current_messages[:-1], use_article,
                error=_ai_chat_error_message(exc), article_title=title,
            )

    chat = await _chat_row(user_id, article_id, db)
    # Empty and touched since the question was asked: the reader cleared the chat, and
    # the late answer must not bring it back. The tokens are spent all the same.
    if chat.messages or chat.updated_at == seen_at:
        _add_exchange(chat, msg_text, response_text)
    chat.total_input_tokens = (chat.total_input_tokens or 0) + in_tok
    chat.total_output_tokens = (chat.total_output_tokens or 0) + out_tok
    chat.updated_at = datetime.now(timezone.utc)
    await db.commit()

    return _render_chat_area(article_id, chat.messages, use_article, article_title=title)


@router.delete("/htmx/articles/{article_id}/ai-chat", response_class=HTMLResponse)
async def htmx_ai_chat_clear(
    article_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    chat = await db.scalar(
        select(ArticleAiChat).where(
            ArticleAiChat.user_id == user.id,
            ArticleAiChat.article_id == article_id,
        )
    )
    if chat is not None:
        chat.messages = []
        chat.updated_at = datetime.now(timezone.utc)
        await db.commit()
    return HTMLResponse(_render_chat_area(article_id, []))
