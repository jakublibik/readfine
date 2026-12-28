"""Feed subscription service: subscribe, unsubscribe, list."""
import logging
import time
from datetime import datetime, timedelta, timezone

import feedparser
from sqlalchemy import delete, exists, func, literal, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession

from app.fetcher.errors import FetchProblem, describe_fetch_error
from app.fetcher.failure import clear_failure_state
from app.fetcher.redirects import url_conflict
from app.fetcher.rss import fetch_and_parse_url, fetch_feed, is_full_content_feed
from app.models.article import SUPPRESSED_BY_BACKLOG, Article, ArticleAiJob, UserArticleState
from app.models.feed import Feed, Folder, UserFeed
from app.models.settings import AppSettings
from app.models.user import User
from app.services.article import (
    drop_unreachable_labels, permanently_kept_exists, permanently_kept_predicate,
    unread_clause, visible_article_clause,
)
from app.services.folder_service import FOLDER_ORDER_DEFAULT, folder_order_clause
from app.services.readable_service import sample_feed_content
from app.services.scope_cleanup import ScopeCleanupResult, strip_scope_references
from app.utils.background import spawn_background
from app.utils.crypto import auth_pair, encrypt, feed_auth
from app.utils.text import feed_title_text
from app.utils.url_validator import (
    async_validate_feed_url,
    redact_url,
    split_url_credentials,
)

logger = logging.getLogger(__name__)

# Recent articles sampled to decide whether a feed already delivers whole articles,
# when subscribing to one that is already in the database. Smaller than the fetcher's
# own sample (readable_service._FULL_CONTENT_SAMPLE): the answer is needed while the
# user waits, and getting it wrong costs them one checkbox in Settings → Feeds.
_SUBSCRIBE_SAMPLE = 5


class FeedSubscriptionError(ValueError):
    """Base for subscribe errors.

    Subclasses ``ValueError`` so existing ``except ValueError`` handlers keep
    working; the typed subclasses let callers map the failure to the right HTTP
    status (or import-loop action) without string-matching the message.
    """


class FeedLimitReached(FeedSubscriptionError):
    """The user is already at their feed-subscription cap."""

    def __init__(self, max_feeds: int):
        self.max_feeds = max_feeds
        super().__init__(f"Feed limit reached ({max_feeds})")


class AlreadySubscribed(FeedSubscriptionError):
    """The user already subscribes to this feed."""

    def __init__(self, message: str = "Already subscribed to this feed"):
        super().__init__(message)


class FeedUrlTaken(FeedSubscriptionError):
    """The new address already belongs to another feed on this instance.

    *feed_id* is the feed holding it, or None when the address was taken concurrently
    and the unique index, rather than our own check, was what said so.
    """

    def __init__(self, feed_id: int | None = None):
        self.feed_id = feed_id
        super().__init__("Another feed on this instance already uses that address")


class FeedFetchError(FeedSubscriptionError):
    """Fetching the address failed: an HTTP error, a timeout, no feed at the address.

    Carries the classified :class:`~app.fetcher.errors.FetchProblem`, so a caller
    decides what to offer next (look for a linked feed, set up a scrape) from
    ``problem.kind`` rather than from the wording of the message.
    """

    def __init__(self, problem: FetchProblem):
        self.problem = problem
        super().__init__(problem.message)


def _raise_fetch_error(exc: Exception) -> None:
    """Re-raise *exc* as :class:`FeedFetchError` when it is a fetch failure. Anything
    else is a bug of ours and is left for the caller's own ``raise``."""
    problem = describe_fetch_error(exc)
    if problem is not None:
        raise FeedFetchError(problem) from exc


class SharedPrivateFeed(FeedSubscriptionError):
    """Refused: a second subscriber on a feed that carries credentials.

    Not reachable from the subscribe flows, which only ever share public rows. It is
    raised by attach_subscriber as the guard on that rule, so a path added later fails
    loudly here rather than quietly handing one subscriber's password to another.
    """

    def __init__(self, feed_id: int):
        self.feed_id = feed_id
        super().__init__("A feed with credentials cannot be shared with another subscriber")


# Feed IDs for which an initial fetch task is already running.
# Prevents duplicate concurrent fetches when multiple users subscribe simultaneously.
_initial_fetch_in_progress: set[int] = set()

# Short-lived cache of a fetched+parsed feed, shared between the "Test feed" step
# and Subscribe so that adding a feed costs a single network request. Without it,
# test + subscribe + initial fetch are three requests within seconds, which trips
# rate-limited sites (e.g. Reddit) into a 429. Public/no-auth feeds only; keyed by
# the (normalized) feed URL. In-process cache — fine for the single-process deploy,
# same as _initial_fetch_in_progress.
_FEED_PREVIEW_TTL = 120.0  # seconds
# url → (expiry, parsed, permanent_url). The third element is the address the URL
# permanently redirects to, so subscribe() can create the feed row on the real
# address without spending a second request to discover it.
_feed_preview_cache: dict[str, tuple[float, feedparser.FeedParserDict, str | None]] = {}


def cache_feed_preview(
    url: str, parsed: feedparser.FeedParserDict, permanent_url: str | None = None
) -> None:
    """Store a successful public-feed parse for brief reuse by subscribe()."""
    now = time.monotonic()
    for stale in [k for k, (exp, _, _) in _feed_preview_cache.items() if exp <= now]:
        _feed_preview_cache.pop(stale, None)
    _feed_preview_cache[url] = (now + _FEED_PREVIEW_TTL, parsed, permanent_url)


def _live_preview(url: str) -> tuple[feedparser.FeedParserDict, str | None] | None:
    """Return the still-fresh cache entry for *url*, evicting an expired one."""
    entry = _feed_preview_cache.get(url)
    if entry is None:
        return None
    expiry, parsed, permanent_url = entry
    if expiry <= time.monotonic():
        _feed_preview_cache.pop(url, None)
        return None
    return parsed, permanent_url


def get_cached_feed_preview(url: str) -> feedparser.FeedParserDict | None:
    """Return a still-fresh cached parse for *url*, else None (evicting if expired)."""
    entry = _live_preview(url)
    return entry[0] if entry else None


def get_cached_permanent_url(url: str) -> str | None:
    """Return the permanent redirect target recorded with *url*'s cached parse."""
    entry = _live_preview(url)
    return entry[1] if entry else None


def may_edit_feed_auth(feed: Feed) -> bool:
    """Whether the caller may write HTTP credentials to *feed*.

    The rule, in one place because it is applied in three: the feed edit form, the
    feeds API, and the template deciding whether to draw the fields at all. They used
    to spell it differently, and the form's version let one subscriber of a shared
    private feed rewrite the password for everybody.

    Sole subscriber only, private or not. Credentials sit on the feed row and go out on
    every subscriber's fetch, so on a shared row editing them means editing someone
    else's. Private is not the same as unshared: migration 0090 turned public rows
    whose address carried credentials private and left their subscribers in place.
    Being public is no obstacle, on the other hand, since setting credentials is what
    makes a row private in the first place.

    The other half of the same rule is attach_subscriber below, which stops a private
    feed from gaining a second subscriber. Together they keep credentials to one person.
    """
    return feed.subscriber_count == 1


def may_edit_feed_url(feed: Feed) -> bool:
    """Whether a subscriber may point *feed* at a different address.

    Sole subscriber only, for the same reason as :func:`may_edit_feed_auth`: the
    address is a column on the shared feed row, so on a row somebody else reads too,
    changing it changes what they read, without them being asked or told. An admin is
    not bound by this — the admin panel edits the row as the operator of the instance,
    which is a different question and leaves an audit entry behind.
    """
    return feed.subscriber_count == 1


def may_edit_feed_settings(feed: Feed) -> bool:
    """Whether a subscriber may change the feed-wide fetch settings of *feed*: the
    fetch interval and a scrape feed's link selector.

    Sole subscriber only, like the address and the credentials. Both used to be open to
    any subscriber of a private feed, but a private row can still be shared (see
    :func:`may_edit_feed_auth`), and on one of those a selector that matches nothing
    stops the feed for everybody. The interval has an admin exception, applied by the
    caller.
    """
    return feed.subscriber_count == 1


async def _verify_feed_url(
    url: str, *, feed_type: str, selector: str | None, auth
) -> str:
    """Fetch *url* to confirm it serves this feed's kind of content. Returns the
    address to store, which is the redirect target when the new address redirects.

    Saving an address nobody has fetched is how a feed ends up quietly dead: the
    subscriber sees the save succeed, and finds out hours later, from an error badge,
    that they typed the wrong thing. Everything here raises ``ValueError``, which the
    two callers already turn into the form's error line.
    """
    if feed_type == "scrape":
        from app.fetcher.scrape import extract_article_links, fetch_page_html
        try:
            html = await fetch_page_html(url, auth=auth)
        except Exception as exc:
            _raise_fetch_error(exc)
            raise ValueError(f"Could not fetch that page: {exc}") from exc
        if selector and not extract_article_links(html, selector, url):
            raise ValueError(
                f"The feed's CSS selector '{selector}' matched no article links on that page."
            )
        return url
    try:
        _, permanent_url = await fetch_and_parse_url(url, auth=auth)
    except Exception as exc:
        _raise_fetch_error(exc)
        raise ValueError(f"Could not fetch that address: {exc}") from exc
    return permanent_url or url


FEED_URL_MAX = 2048  # feeds.feed_url is varchar(2048)


def _check_url_length(url: str) -> None:
    """Refuse an address the column cannot hold, before anything fetches it.

    Past the column it would fail as a database error on insert, and cutting it
    down would store and poll a different address from the one that was checked.
    """
    if len(url) > FEED_URL_MAX:
        raise ValueError(f"Feed URL is too long (max {FEED_URL_MAX} characters)")


async def change_feed_url(
    db: AsyncSession, feed: Feed, new_url: str, *, verify: bool = True
) -> bool:
    """Point *feed* at *new_url*, keeping its articles, subscribers and settings.

    The address is the one thing about a feed that used to be unchangeable, which
    left re-subscribing as the only way to follow a feed that moved without a 301 —
    and that drops every article and every read/starred state with the old row. Only
    ``feeds.feed_url`` moves here; nothing on ``articles`` is touched, so the history
    survives the move and the fetcher deduplicates the overlap the new address serves
    by the same guid/link keys it always uses.

    Returns True when the address changed, False when it already was the one asked
    for. Raises ``ValueError`` for an address that will not validate or fetch, and
    :class:`FeedUrlTaken` when another feed on the instance holds it — deliberately
    not a merge, because merging two feeds' subscribers and articles is a different
    operation with a different set of things that can go wrong.

    *verify* skips the confirming fetch. It exists for the caller that has to be able
    to fix an address while the host is down, which is the admin panel.
    """
    new_url = (new_url or "").strip()
    if not new_url:
        raise ValueError("Feed URL cannot be empty")
    _check_url_length(new_url)

    # Credentials in the address move into the auth columns, as they do on subscribe:
    # left in feed_url they would reach the backups, the admin screens and an OPML
    # export in clear text. On a shared row they cannot be accepted at all — writing
    # them would make the row private under somebody else's subscription.
    url, auth_user, auth_pass = split_url_credentials(new_url)
    if (auth_user is not None or auth_pass is not None) and feed.subscriber_count > 1:
        raise ValueError(
            "That address carries a username and password, and this feed is shared with "
            "other people. Subscribe to it separately to have a private copy of your own."
        )
    if auth_user and len(auth_user) > 255:
        raise ValueError("Username is too long (max 255 characters)")

    new_auth = auth_pair(auth_user, auth_pass)
    if url == feed.feed_url and new_auth is None:
        return False

    await async_validate_feed_url(url)

    selector = (feed.type_config or {}).get("article_links_selector")
    auth = new_auth or feed_auth(
        feed.fetch_auth_user, feed.fetch_auth_pass_encrypted, context=f"feed {feed.id}"
    )
    if verify:
        url = await _verify_feed_url(
            url, feed_type=feed.feed_type, selector=selector, auth=auth
        )
        if url == feed.feed_url and new_auth is None:
            # The new address redirects back onto the one already stored.
            return False

    becomes_private = feed.is_private or new_auth is not None
    other_id = await url_conflict(
        db, feed_id=feed.id, url=url, feed_type=feed.feed_type,
        selector=selector, is_private=becomes_private,
    )
    if other_id is not None:
        raise FeedUrlTaken(other_id)

    old_url = feed.feed_url
    feed.feed_url = url
    if new_auth is not None:
        feed.fetch_auth_user = auth_user
        # Non-NULL rather than truthy, the rule crypto.feed_auth reads them back under.
        feed.fetch_auth_pass_encrypted = encrypt(auth_pass) if auth_pass is not None else None
        feed.is_private = True
    if feed.feed_type == "scrape":
        # A scrape feed's site *is* the page it scrapes (see subscribe_scrape).
        feed.site_url = url
    # The validators describe a body served by the old address; kept, the first poll of
    # the new one would be a conditional request whose 304 means nothing here.
    feed.etag = None
    feed.last_modified = None
    # Changing the address is also the answer to "this feed is broken", so it clears the
    # failure trail the broken address left, deferral included, the same as saving the
    # edit form does.
    clear_failure_state(feed)
    # Due at the next scheduler tick rather than one interval after the last poll of an
    # address we are no longer using.
    feed.last_fetched_at = None
    try:
        await db.commit()
    except IntegrityError:
        # Lost a race to the same address (the partial unique indexes from migration
        # 0037 are the backstop behind the conflict check above).
        await db.rollback()
        raise FeedUrlTaken() from None
    logger.info(
        "Feed %d URL changed: %s -> %s", feed.id, redact_url(old_url), redact_url(url)
    )
    return True


async def attach_subscriber(feed: Feed, user: User, db: AsyncSession, **fields) -> UserFeed:
    """Add *user* to *feed*, the only supported way to create a UserFeed row.

    Holds the rule that a private feed has exactly one subscriber. Credentials live on
    the feed row and are sent on every subscriber's behalf, so a second subscriber on a
    private row means one person's password fetching for another, and either of them
    able to rewrite or clear it for both. Both subscribe paths already avoid it by
    looking up public rows only, but that is a property of a SELECT two functions away
    from the write; here it is a rule at the write itself, where a later path that
    reaches for this helper cannot miss it.

    The rule's other half is in the feed edit form and the feeds API: a shared feed
    cannot be turned private by putting credentials on it. Someone who wants their own
    credentialed copy adds the address a second time with them, which lands here on a
    row of its own.

    Does not commit; the caller does, and both callers translate the unique violation
    on (user_id, feed_id) into AlreadySubscribed.
    """
    if feed.is_private and feed.subscriber_count > 0:
        raise SharedPrivateFeed(feed.id)
    await db.execute(
        update(Feed).where(Feed.id == feed.id).values(subscriber_count=Feed.subscriber_count + 1)
    )
    user_feed = UserFeed(user_id=user.id, feed_id=feed.id, **fields)
    db.add(user_feed)
    return user_feed


async def _raise_if_already_subscribed_private(
    db: AsyncSession,
    user: User,
    url: str,
    fetch_auth_user: str | None,
    selector: str | None = None,
) -> None:
    """Refuse a second subscription to a feed the user already has credentials for.

    A feed carrying credentials gets a row of its own, which is what keeps one
    subscriber's password off everyone else's fetches. That also puts it out of reach
    of the shared-row lookup, the one that would otherwise notice the user is already
    subscribed, so without this the same address added twice would quietly become two
    feeds: two rows in the sidebar and two fetches an hour for one feed.

    Scoped to rows this user already subscribes to, so two people using the same
    credentialed address still get a row each rather than silently sharing one.
    """
    if fetch_auth_user is None:
        return
    stmt = (
        select(UserFeed.id)
        .join(Feed, Feed.id == UserFeed.feed_id)
        .where(
            UserFeed.user_id == user.id,
            Feed.feed_url == url,
            Feed.is_private == True,  # noqa: E712
            Feed.fetch_auth_user == fetch_auth_user,
        )
        .limit(1)
    )
    if selector is not None:
        stmt = stmt.where(Feed.type_config["article_links_selector"].astext == selector)
    if await db.scalar(stmt) is not None:
        raise AlreadySubscribed()


async def _score_existing_articles(db: AsyncSession, user: User, feed: Feed) -> None:
    """Give the reader relevance scores on a shared feed's articles from before them.

    Only newly fetched articles are scored as they come in, so without this a feed
    that was already on the instance shows no scores until the next nightly pass.
    The subscription is committed by now and must not depend on this.
    """
    from app.services.lexical_score_service import score_subscribed_feed
    user_id, feed_id = user.id, feed.id
    try:
        await score_subscribed_feed(db, user_id, feed_id)
    except Exception:
        logger.warning("Scoring feed %s for user %s on subscribe failed",
                       feed_id, user_id, exc_info=True)
        await db.rollback()
        # The rollback expires both, and the caller reads them on; a lazy load is
        # not allowed here.
        await db.refresh(user)
        await db.refresh(feed)


# A feed already on the instance comes with everything it has stored, up to the
# retention horizon: about 900 articles for The Verge at 60 days, where the same
# feed added fresh brings the 15 in its RSS. What the new subscriber gets unread is
# the last week, the window the relevance backfill and Top picks look at, and at
# least the newest few, so a slow blog still shows its last posts, as it would fresh.
_BACKLOG_UNREAD_DAYS = 7
_BACKLOG_UNREAD_MIN = 10


async def _mark_backlog_read(db: AsyncSession, user: User, feed: Feed) -> None:
    """Mark a shared feed's older articles read for a reader who just subscribed.

    Stamped suppressed_by='backlog', so they count as no one's reading and stay
    in Show read and search. A reader coming back to a feed keeps the state rows
    they already have (the ones unsubscribe left: starred, archived, saved). The
    subscription is committed by now and must not depend on this.
    """
    user_id, feed_id = user.id, feed.id
    now = datetime.now(timezone.utc)
    when = func.coalesce(Article.published_at, Article.fetched_at)
    live = (Article.feed_id == feed_id, Article.trimmed_at.is_(None))
    newest = (select(Article.id).where(*live)
              .order_by(when.desc(), Article.id.desc()).limit(_BACKLOG_UNREAD_MIN))
    backlog = select(
        literal(user_id), Article.id, literal(True), literal(False), literal(False),
        literal(now), literal(now), literal(SUPPRESSED_BY_BACKLOG),
    ).where(
        *live,
        when < now - timedelta(days=_BACKLOG_UNREAD_DAYS),
        Article.id.not_in(newest),
    )
    try:
        await db.execute(
            pg_insert(UserArticleState).from_select(
                ["user_id", "article_id", "is_read", "is_starred", "is_archived",
                 "read_at", "suppressed_at", "suppressed_by"],
                backlog,
            ).on_conflict_do_nothing(index_elements=["user_id", "article_id"])
        )
        await db.commit()
    except Exception:
        logger.warning("Marking the backlog of feed %s read for user %s failed",
                       feed_id, user_id, exc_info=True)
        await db.rollback()
        # As in _score_existing_articles: the caller reads both on.
        await db.refresh(user)
        await db.refresh(feed)


async def _check_subscribe_preconditions(
    user: User, folder_id: int | None, db: AsyncSession
) -> None:
    """The checks every new subscription passes first: the folder is the user's own,
    and the user is below the instance's feed cap (admins are exempt)."""
    if folder_id is not None:
        folder_result = await db.execute(
            select(Folder).where(Folder.id == folder_id, Folder.user_id == user.id)
        )
        if not folder_result.scalar_one_or_none():
            raise ValueError("Folder not found")

    if user.role != "admin":
        app_settings_result = await db.execute(
            select(AppSettings.max_feeds_per_user).where(AppSettings.id == 1)
        )
        max_feeds = app_settings_result.scalar_one_or_none() or 200
        count_result = await db.execute(
            select(func.count(UserFeed.id)).where(UserFeed.user_id == user.id)
        )
        if (count_result.scalar() or 0) >= max_feeds:
            raise FeedLimitReached(max_feeds)


async def subscribe(
    user: User,
    url: str,
    folder_id: int | None,
    custom_title: str | None,
    fetch_auth_user: str | None,
    fetch_auth_pass: str | None,
    db: AsyncSession,
    is_private: bool = False,
    trigger_initial_fetch: bool = True,
    import_mode: str = "recent",
    import_limit: int = 500,
    fetch_interval_min: int | None = None,
    verify: bool = True,
    prefetched: tuple[feedparser.FeedParserDict, str | None] | None = None,
    address_validated: bool = False,
) -> UserFeed:
    """
    Subscribe a user to a feed URL.

    Public feeds (no auth) are shared: if the feed already exists in DB, the
    existing row is reused. Private feeds always get a dedicated row.

    ``verify=False`` creates a new feed without fetching it first, titled from
    ``custom_title`` or the address. For an OPML import whose check of the
    address hit a rate limit or a server error, or ran out of time: the backup
    says it is a feed, and the first fetch finds out the rest.

    ``prefetched`` is ``(parsed, permanent_url)`` from a ``fetch_and_parse_url`` the
    caller already ran on *url*, used instead of fetching it again. The OPML import
    checks its feeds side by side ahead of subscribing them one by one.

    ``address_validated`` skips the SSRF lookup below, for a caller that has just run
    ``async_validate_feed_url`` on this same *url* (the import, again, which does
    those lookups side by side too). The fetcher validates the address again on
    every fetch.

    Credentials written into the address (``https://user:pass@host/feed``) are moved
    into the auth columns before anything else happens, so the password is encrypted
    like any other, never reaches ``feeds.feed_url`` (and from there the backups, the
    admin screens, the feed's own display name and an OPML export), and the row is
    recognised as private rather than shared with everyone else on the instance.
    """
    url, url_auth_user, url_auth_pass = split_url_credentials(url)
    if url_auth_user is not None and not fetch_auth_user and not fetch_auth_pass:
        # Only when the form left both fields empty: pairing a typed username with a
        # password out of the address would authenticate as neither.
        fetch_auth_user, fetch_auth_pass = url_auth_user, url_auth_pass
    if fetch_auth_user and len(fetch_auth_user) > 255:
        raise ValueError("Username is too long (max 255 characters)")
    _check_url_length(url)

    is_private = is_private or bool(fetch_auth_user or fetch_auth_pass)

    # SSRF protection
    if not address_validated:
        await async_validate_feed_url(url)
    await _check_subscribe_preconditions(user, folder_id, db)

    feed: Feed | None = None
    parsed = None
    # Both halves or nothing, the same rule feed_auth reads them back under.
    auth = auth_pair(fetch_auth_user, fetch_auth_pass)

    async def _existing_public_feed(feed_url: str) -> Feed | None:
        """The shared public feed row at *feed_url*, if any (raises if subscribed)."""
        if is_private:
            return None
        existing = await db.execute(
            select(Feed).where(Feed.feed_url == feed_url, Feed.is_private == False)
        )
        found = existing.scalar_one_or_none()
        if found:
            already = await db.execute(
                select(UserFeed).where(
                    UserFeed.user_id == user.id,
                    UserFeed.feed_id == found.id,
                )
            )
            if already.scalar_one_or_none():
                raise AlreadySubscribed()
        return found

    await _raise_if_already_subscribed_private(db, user, url, fetch_auth_user)
    feed = await _existing_public_feed(url)

    if feed is None:
        # Reuse a recent Test-step parse if available so the whole add flow is a
        # single network request (avoids tripping rate limits like Reddit's). Only
        # public feeds are cached; private/auth feeds always fetch fresh.
        if prefetched is not None and not is_private:
            parsed, permanent_url = prefetched
        else:
            parsed = None if is_private else get_cached_feed_preview(url)
            permanent_url = None if is_private else get_cached_permanent_url(url)
        if parsed is None and verify:
            try:
                parsed, permanent_url = await fetch_and_parse_url(url, auth=auth)
            except Exception as exc:
                _raise_fetch_error(exc)
                raise

        # Create the row on the address the host actually serves. Storing the URL the
        # user typed would make every later poll walk the same redirect chain, and on
        # an OPML re-import it would create a second row for a feed we already have.
        # One too long to store keeps the typed address, which still works.
        if permanent_url and permanent_url != url and len(permanent_url) <= FEED_URL_MAX:
            url = permanent_url
            await _raise_if_already_subscribed_private(db, user, url, fetch_auth_user)
            feed = await _existing_public_feed(url)

    is_new_feed = feed is None
    if feed is None:
        title = (
            custom_title
            or (parsed is not None
                and feed_title_text(parsed.feed.get("title"), parsed.feed.get("title_detail")))
            or url
        )
        site_url = parsed.feed.get("link") if parsed is not None else None

        feed = Feed(
            feed_url=url,
            is_private=is_private,
            fetch_auth_user=fetch_auth_user if is_private else None,
            # Non-NULL rather than truthy: an address of the form
            # https://user@host/feed authenticates with an empty password, and the
            # pair only survives the move if both columns are written. See
            # app.utils.crypto.feed_auth, which reads them back under the same rule.
            fetch_auth_pass_encrypted=(
                encrypt(fetch_auth_pass) if is_private and fetch_auth_pass is not None else None
            ),
            title=title[:255],
            site_url=site_url[:2048] if site_url else None,
            subscriber_count=0,
            fetch_interval_min=fetch_interval_min,
        )
        try:
            # In a savepoint: another request can create the same public feed while
            # this one is fetching it, and the unique index then fails this insert.
            # Only the insert is undone, so the caller's session stays usable.
            async with db.begin_nested():
                db.add(feed)
                await db.flush()  # get feed.id
        except IntegrityError:
            feed = await _existing_public_feed(url)
            if feed is None:
                raise
            is_new_feed = False

    # Determine whether readable extraction makes sense for this feed
    if parsed is not None:
        # New feed: check entries we just fetched
        extract_readable = not is_full_content_feed(parsed)
    elif is_new_feed:
        # Unverified, nothing to look at yet: on, as for a scrape feed. The fetcher's
        # auto-disable turns it off once the articles turn out to be full text.
        extract_readable = True
    else:
        # Existing feed: ask the same measurement the fetcher's auto-disable uses, so
        # the two cannot disagree about the same feed. A smaller sample, because this
        # answer is needed now and the decision is undone by one checkbox, where
        # auto-disable turns extraction off for every subscriber at once.
        sample = await sample_feed_content(feed.id, db, limit=_SUBSCRIBE_SAMPLE)
        extract_readable = not sample.is_full_content

    user_feed = await attach_subscriber(
        feed, user, db,
        folder_id=folder_id,
        custom_title=custom_title[:255] if custom_title else None,
        extract_readable=extract_readable,
    )
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise AlreadySubscribed()
    if not is_new_feed:
        await _mark_backlog_read(db, user, feed)
        await _score_existing_articles(db, user, feed)
    await db.refresh(user_feed)
    user_feed.feed = feed

    # Kick off initial fetch in the background (skip if already running for this feed).
    # Mark in-progress synchronously here, before spawning the task: if .add() lived
    # inside _initial_fetch it would only run once the task is scheduled, so two
    # concurrent subscribes to the same new feed could both pass the guard and fetch
    # it twice. (Downstream dedup makes that safe, just wasteful.)
    if trigger_initial_fetch and feed.id not in _initial_fetch_in_progress:
        _initial_fetch_in_progress.add(feed.id)
        # Reuse the parse we already have (new public feed) so the initial import
        # doesn't re-download — one fetch for the whole subscribe.
        spawn_background(
            _initial_fetch(feed.id, import_mode, import_limit, prefetched=parsed),
            name=f"initial-fetch-{feed.id}",
        )

    return user_feed


async def _initial_fetch(
    feed_id: int,
    import_mode: str = "recent",
    import_limit: int = 500,
    prefetched: feedparser.FeedParserDict | None = None,
) -> None:
    """Run an immediate fetch for a newly subscribed feed.

    import_mode "recent" (default): import only articles published within the retention
    horizon (published_cutoff), no count limit. import_mode "latest": no time cutoff,
    import up to import_limit newest articles (e.g. pulling a full archive feed).

    The caller (subscribe) already added feed_id to _initial_fetch_in_progress;
    this only owns the discard.
    """
    try:
        import app.database as db_module
        if db_module.async_session_factory is None:
            return
        async with db_module.async_session_factory() as session:
            feed = await session.get(Feed, feed_id)
            if not feed:
                return
            # Scheduler may have already fetched this feed while we were queued
            if feed.last_fetched_at is not None:
                return
            published_cutoff = None
            initial_limit: int | None = None
            if import_mode == "latest":
                initial_limit = import_limit
            else:
                # Recent: bound the import to the retention horizon so we don't pull
                # (and run readable/scoring on) articles the purge would soon remove.
                days = (await session.execute(
                    select(AppSettings.default_purge_after_days).where(AppSettings.id == 1)
                )).scalar_one_or_none()
                if days:
                    published_cutoff = datetime.now(timezone.utc) - timedelta(days=days)
            await fetch_feed(
                feed, session, initial_limit=initial_limit, published_cutoff=published_cutoff,
                prefetched=prefetched,
            )
    finally:
        _initial_fetch_in_progress.discard(feed_id)


async def subscribe_scrape(
    user: User,
    url: str,
    selector: str,
    title: str,
    folder_id: int | None,
    db: AsyncSession,
    fetch_interval_min: int | None = None,
    validate_selector: bool = True,
) -> UserFeed:
    """Subscribe a user to a scrape-type feed (URL + CSS selector pair).

    With validate_selector=False the live page fetch + selector check is skipped
    (used by OPML import to restore a previously-working scrape feed even when the
    page is momentarily unreachable); the background initial fetch still runs.

    A page behind HTTP credentials is scraped by writing them into its address, the
    only way they can be given for a scrape feed. They are moved into the auth columns
    here, as they are for RSS: left in the address they would be copied by ``urljoin``
    into the address of every article the page links to.
    """
    url, auth_user, auth_pass = split_url_credentials(url)
    auth = auth_pair(auth_user, auth_pass)
    is_private = auth is not None
    if auth_user and len(auth_user) > 255:
        raise ValueError("Username is too long (max 255 characters)")
    _check_url_length(url)

    await async_validate_feed_url(url)
    await _check_subscribe_preconditions(user, folder_id, db)

    selector = selector.strip()
    if not selector:
        raise ValueError("CSS selector is required")
    if len(selector) > 500:
        raise ValueError("CSS selector is too long (max 500 characters)")
    # Syntax always, even when the live check below is skipped: an OPML backup can
    # carry a selector that never compiled.
    from app.fetcher.scrape import check_selector, extract_article_links, fetch_page_html
    check_selector(selector)

    # Validate selector against the live page before saving
    if validate_selector:
        try:
            html = await fetch_page_html(url, auth=auth)
        except Exception as exc:
            _raise_fetch_error(exc)
            raise ValueError(f"Could not fetch the page: {exc}") from exc
        links = extract_article_links(html, selector, url)
        if not links:
            raise ValueError(
                f"CSS selector '{selector}' matched no article links on the page. "
                "Use the Preview button to test your selector before saving."
            )

    await _raise_if_already_subscribed_private(db, user, url, auth_user, selector=selector)

    # Share public scrape feeds with matching URL + selector. A feed with credentials
    # is never shared, so it skips the lookup and always gets a row of its own.
    feed = None if is_private else (await db.execute(
        select(Feed).where(
            Feed.feed_url == url,
            Feed.feed_type == "scrape",
            Feed.is_private == False,
            Feed.type_config["article_links_selector"].astext == selector,
        )
    )).scalar_one_or_none()
    is_new_feed = feed is None

    if feed:
        already = await db.execute(
            select(UserFeed).where(UserFeed.user_id == user.id, UserFeed.feed_id == feed.id)
        )
        if already.scalar_one_or_none():
            raise AlreadySubscribed(f"Already subscribed to this URL with the same CSS selector ({selector})")
    else:
        feed = Feed(
            feed_url=url,
            feed_type="scrape",
            is_private=is_private,
            fetch_auth_user=auth_user,
            # See subscribe(): non-NULL, not truthy, so an empty password survives.
            fetch_auth_pass_encrypted=encrypt(auth_pass) if auth_pass is not None else None,
            title=title[:255],
            site_url=url,
            type_config={"article_links_selector": selector},
            subscriber_count=0,
            fetch_interval_min=fetch_interval_min,
        )
        db.add(feed)
        await db.flush()

    user_feed = await attach_subscriber(
        feed, user, db, folder_id=folder_id, extract_readable=True,
    )
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise AlreadySubscribed(f"Already subscribed to this URL with the same CSS selector ({selector})")
    if not is_new_feed:
        await _mark_backlog_read(db, user, feed)
        await _score_existing_articles(db, user, feed)
    await db.refresh(user_feed)

    # Mark in-progress synchronously before spawning (see subscribe() for why).
    if is_new_feed and feed.id not in _initial_fetch_in_progress:
        _initial_fetch_in_progress.add(feed.id)
        spawn_background(_initial_fetch_scrape(feed.id), name=f"initial-fetch-{feed.id}")

    return user_feed


async def _initial_fetch_scrape(feed_id: int) -> None:
    """Run an immediate scrape for a newly subscribed scrape feed.

    The caller (subscribe_scrape) already added feed_id to
    _initial_fetch_in_progress; this only owns the discard.
    """
    try:
        import app.database as db_module
        from app.fetcher.scrape import fetch_scrape_feed
        if db_module.async_session_factory is None:
            return
        async with db_module.async_session_factory() as session:
            feed = await session.get(Feed, feed_id)
            if not feed or feed.last_fetched_at is not None:
                return
            await fetch_scrape_feed(feed, session)
    finally:
        _initial_fetch_in_progress.discard(feed_id)


async def unsubscribe(user: User, user_feed_id: int, db: AsyncSession) -> ScopeCleanupResult:
    """Remove a user's subscription with full lifecycle cleanup.

    1. Deletes UserArticleState rows for articles the user does not keep for good,
       and the user's pending AI jobs on those articles.
    2. Deletes the UserFeed row.
    3. Decrements subscriber_count on the Feed.
    4. If subscriber_count reaches 0: deletes orphan articles (kept for good by
       nobody) and the Feed itself if no articles remain.
    5. Strips the feed from the user's filter/catchup/briefing scopes.

    "Kept for good" is ``permanently_kept_predicate`` — starred, archived or saved
    by URL. Saving belongs there for the same reason starring does, and an article
    can be saved by a user who never subscribed to the feed it came in through
    (a paste that deduped onto it), so both the row-level delete and the
    article-level one have to ask the shared question rather than their own.

    Returns the scope-cleanup report (filters deactivated / briefings disabled).
    """
    result = await db.execute(
        select(UserFeed).where(UserFeed.id == user_feed_id, UserFeed.user_id == user.id)
    )
    user_feed = result.scalar_one_or_none()
    if not user_feed:
        raise ValueError("Subscription not found")

    feed_id = user_feed.feed_id

    # 1. Drop this user's state for the feed's articles, except what they keep for good
    article_ids_subq = select(Article.id).where(Article.feed_id == feed_id).scalar_subquery()
    await db.execute(
        delete(UserArticleState).where(
            UserArticleState.user_id == user.id,
            UserArticleState.article_id.in_(article_ids_subq),
            ~permanently_kept_predicate(),
        )
    )
    # A job still queued would score the article afterwards, write a fresh state
    # row and run the AI filters on it, which can label or star an article the
    # user just let go of. What they keep still has its state row; that is the
    # one case the job stays for. A running job is locked for as long as the model
    # takes, so it is passed over rather than waited for.
    await db.execute(
        delete(ArticleAiJob).where(ArticleAiJob.id.in_(
            select(ArticleAiJob.id).where(
                ArticleAiJob.user_id == user.id,
                ArticleAiJob.status == "pending",
                ArticleAiJob.article_id.in_(article_ids_subq),
                ~exists().where(
                    UserArticleState.user_id == user.id,
                    UserArticleState.article_id == ArticleAiJob.article_id,
                ),
            ).with_for_update(skip_locked=True)
        ))
    )

    # 2. Delete the subscription, and the user's labels on what it alone gave them
    await db.delete(user_feed)
    await db.flush()
    await drop_unreachable_labels(
        db, user.id, select(Article.id).where(Article.feed_id == feed_id)
    )

    # 3. Atomically decrement subscriber_count (floor 0)
    await db.execute(
        update(Feed)
        .where(Feed.id == feed_id)
        .values(subscriber_count=func.greatest(Feed.subscriber_count - 1, 0))
    )
    result = await db.execute(select(Feed).where(Feed.id == feed_id))
    feed = result.scalar_one_or_none()

    if feed:
        # 4. If no subscribers left: orphan surviving articles, delete the rest, delete the feed
        if feed.subscriber_count == 0:
            kept_by_someone = permanently_kept_exists()
            # Surviving articles (kept for good by someone): detach from feed (feed_id = NULL)
            await db.execute(
                update(Article)
                .where(Article.feed_id == feed_id, kept_by_someone)
                .values(feed_id=None)
            )
            # Delete the remaining articles (kept for good by nobody)
            await db.execute(
                delete(Article).where(
                    Article.feed_id == feed_id,
                    ~kept_by_someone,
                )
            )
            # Always delete the feed — no subscribers remain
            await db.delete(feed)

    # Strip this feed from the user's filter/catchup/briefing scopes so it does
    # not dangle after the subscription is gone.
    cleanup = await strip_scope_references(db, kind="feed", ref_id=feed_id, user_id=user.id)

    await db.commit()
    return cleanup


async def cleanup_user_feeds(user_id: int, db: AsyncSession) -> None:
    """Clean up all feed subscriptions for a user being deleted (no commit).

    For each subscription: removes UserArticleState rows, decrements subscriber_count,
    and deletes the feed + its articles if no subscribers remain. Finally deletes the
    feedless articles (saved by URL, or left behind by an earlier unsubscribe) that
    only this account kept.
    Called by admin delete_user and self-service account deletion before the user
    row is deleted.
    """
    user_feeds_result = await db.execute(
        select(UserFeed).where(UserFeed.user_id == user_id)
    )
    user_feeds = user_feeds_result.scalars().all()

    # Same rule as unsubscribe: an article another user keeps for good must outlive
    # this account's feeds, and saving counts as keeping. Unlike unsubscribe, this
    # account's own stars and saves do not count: its state rows are about to go with
    # it, and an article kept only by them would be left behind with no owner.
    kept_by_someone = permanently_kept_exists(exclude_user_id=user_id)

    for uf in user_feeds:
        feed_id = uf.feed_id
        article_ids_subq = select(Article.id).where(Article.feed_id == feed_id).scalar_subquery()

        await db.execute(
            delete(UserArticleState).where(
                UserArticleState.user_id == user_id,
                UserArticleState.article_id.in_(article_ids_subq),
                ~permanently_kept_predicate(),
            )
        )
        await db.delete(uf)
        await db.execute(
            update(Feed)
            .where(Feed.id == feed_id)
            .values(subscriber_count=func.greatest(Feed.subscriber_count - 1, 0))
        )
        feed = await db.scalar(select(Feed).where(Feed.id == feed_id))
        if feed and feed.subscriber_count == 0:
            await db.execute(
                update(Article)
                .where(Article.feed_id == feed_id, kept_by_someone)
                .values(feed_id=None)
            )
            await db.execute(
                delete(Article).where(Article.feed_id == feed_id, ~kept_by_someone)
            )
            await db.delete(feed)

    # Feedless articles this account kept and nobody else does.
    own_state = (
        select(UserArticleState.article_id)
        .where(UserArticleState.article_id == Article.id, UserArticleState.user_id == user_id)
        .correlate(Article)
        .exists()
    )
    await db.execute(
        delete(Article).where(Article.feed_id.is_(None), own_state, ~kept_by_someone)
    )


async def attach_unread_counts(user_id: int, user_feeds, db: AsyncSession) -> None:
    """Set each feed's ``unread_count`` from a value computed fresh from the DB.

    ``UserFeed`` stores no unread column; every API response that carries the
    number computes it on read (excluding retention-trimmed stubs), matching what
    the web UI shows. Writes a plain, non-persisted attribute on each ORM object;
    the GET path never commits, so nothing is written back to the DB.
    """
    if not user_feeds:
        return
    feed_ids = [uf.feed_id for uf in user_feeds]
    fresh = dict((await db.execute(
        select(Article.feed_id, func.count(Article.id))
        .outerjoin(
            UserArticleState,
            (UserArticleState.article_id == Article.id)
            & (UserArticleState.user_id == user_id),
        )
        .where(Article.feed_id.in_(feed_ids), visible_article_clause(), unread_clause())
        .group_by(Article.feed_id)
    )).all())
    for uf in user_feeds:
        uf.unread_count = fresh.get(uf.feed_id, 0)


async def list_user_feeds(
    user: User, db: AsyncSession, include_unread: bool = False,
    folder_order: str = FOLDER_ORDER_DEFAULT,
) -> list[UserFeed]:
    """Return all subscriptions for a user, grouped by folder, feeds alphabetical.

    Folders follow ``folder_order`` ("name" or "custom", from the user's
    settings) and feeds with no folder come last either way. The mode is a
    parameter rather than something this reads for itself: most callers already
    hold the settings row, and passing it keeps one query out of every sidebar
    render.

    With ``include_unread=True`` each returned object gets an ``unread_count``
    computed fresh from the DB (excluding retention-trimmed stubs), matching what
    the web UI shows. Off by default so web callers, which compute their own
    counts, don't pay for a redundant query.
    """
    result = await db.execute(
        select(UserFeed)
        .join(Feed, Feed.id == UserFeed.feed_id)
        .outerjoin(Folder, Folder.id == UserFeed.folder_id)
        .options(selectinload(UserFeed.feed), selectinload(UserFeed.folder))
        .where(UserFeed.user_id == user.id)
        .order_by(
            *folder_order_clause(folder_order),
            func.lower(func.coalesce(UserFeed.custom_title, Feed.title)),
        )
    )
    user_feeds = result.scalars().all()

    if include_unread:
        await attach_unread_counts(user.id, user_feeds, db)

    return user_feeds
