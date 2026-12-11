from datetime import datetime
from sqlalchemy import (
    BigInteger, Boolean, Computed, DateTime, Float, Integer, SmallInteger,
    String, Text, ForeignKey, func, false, CheckConstraint, UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


class Article(Base):
    __tablename__ = "articles"
    __table_args__ = (
        CheckConstraint(
            "readable_status IN ('pending', 'success', 'failed', 'skipped')",
            name="ck_articles_readable_status",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    feed_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("feeds.id", ondelete="SET NULL"))
    guid: Mapped[str] = mapped_column(String(2048), nullable=False)
    guid_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    url: Mapped[str | None] = mapped_column(String(2048))
    url_normalized: Mapped[str | None] = mapped_column(String(2048), index=True)
    title: Mapped[str] = mapped_column(String(1000), nullable=False)
    # Generated in the database (see migration 0098) because articles are inserted from
    # three different places and a value computed in Python would sooner or later be
    # missing from one of them. Never assign to it.
    title_norm: Mapped[str | None] = mapped_column(
        Text, Computed("immutable_unaccent(lower(title))", persisted=True)
    )
    # Id of the oldest article in this story group (cross-source near-duplicates of one
    # piece of news). NULL = no known counterpart. Global, not per user: a member may
    # well come from a feed the reader doesn't subscribe to, so anything user-facing has
    # to filter the group through article_access_predicate.
    story_id: Mapped[int | None] = mapped_column(BigInteger)
    author: Mapped[str | None] = mapped_column(String(255))
    content: Mapped[str | None] = mapped_column(Text)
    content_source: Mapped[str | None] = mapped_column(String(20))
    readable_content: Mapped[str | None] = mapped_column(Text)
    readable_status: Mapped[str] = mapped_column(String(10), nullable=False, default="skipped")
    readable_error: Mapped[str | None] = mapped_column(String(500))
    readable_retries: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)
    readable_next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    readable_failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    summary: Mapped[str | None] = mapped_column(Text)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    estimated_read_min: Mapped[int | None] = mapped_column(SmallInteger)
    word_count: Mapped[int | None] = mapped_column(Integer)
    image_url: Mapped[str | None] = mapped_column(String(2048))
    # Set by the retention trim pass (#tiered retention): body stripped to a profile
    # snippet, article hidden from listings/search/counts. NULL = not trimmed.
    trimmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    # Relationships
    feed: Mapped["Feed | None"] = relationship(back_populates="articles")
    user_states: Mapped[list["UserArticleState"]] = relationship(back_populates="article", cascade="all, delete-orphan")
    article_labels: Mapped[list["ArticleLabel"]] = relationship(back_populates="article", cascade="all, delete-orphan")

    @property
    def readable_active(self) -> bool:
        """A first extraction attempt is in flight, with no failure behind it yet.

        'pending' alone is not enough: a transient failure leaves the article there
        too, with a backoff running and readable_retries counting the attempts spent.
        The reader sees a spinner for the first case and "another attempt is
        scheduled" for the second, so the two must not be conflated.

        Copied onto ArticleResponse / ArticleListItem when they are built, which is
        what the templates read; that copy is a snapshot, and an extraction finishing
        afterwards leaves it stale until the next render.
        """
        return self.readable_status == "pending" and not self.readable_retries


# The values UserArticleState.suppressed_by takes, one per writer. Named in one place
# because writers and readers have to agree on them exactly (story_service's reopen may
# undo only its own reads, the settings counter shows only the similar ones, the backlog
# stats count filter and url), and a new writer belongs here too.
SUPPRESSED_BY_URL = "url"          # fetcher.rss: the same link in two feeds
SUPPRESSED_BY_FILTER = "filter"    # filter_service: a mark_read action
SUPPRESSED_BY_STORY = "story"      # story_service: the reader finished the story
SUPPRESSED_BY_BULK = "bulk"        # mark everything in a view (or saved search) read
SUPPRESSED_BY_SIMILAR = "similar"  # fetcher.stories: repeats a story already read
SUPPRESSED_BY_BACKLOG = "backlog"  # services.feed: older than the subscription

# The suppressed_by values that make a read the reader's own doing, for counting active
# readers (admin_service.count_active_readers): an unmarked read, or a mark-all-read
# they chose to make. It lists what counts rather than what does not, so a new
# automatic writer above stays out until someone decides otherwise. 'story' is left
# out because the day already carries the article whose reading finished the story.
USER_READ_SUPPRESSED_BY = (None, SUPPRESSED_BY_BULK)


class UserArticleState(Base):
    __tablename__ = "user_article_states"

    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    article_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("articles.id", ondelete="CASCADE"), primary_key=True)
    is_read: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Set when the machine wrote is_read, not the user: the cross-feed URL dedup and the
    # filter `mark_read` action. Story dedup reads "the user has already seen this news"
    # off is_read, and without this marker an automatic read would count as having seen
    # it and cascade into suppressing coverage nobody ever laid eyes on.
    suppressed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Which machine wrote it, one of the SUPPRESSED_BY_* values above. 'bulk' says the
    # reader will not read these rather than that they have. Only 'similar' is the
    # opt-in suppression, and the settings counter has to show that one alone, or the
    # number the reader watches the threshold by counts four other things as well.
    suppressed_by: Mapped[str | None] = mapped_column(String(12))
    # When the suppression rule took this article out of the reader's unread list. The
    # two columns above are the live decision and every human read clears them, which
    # makes them no record of anything: checking a hidden article is reading it, and it
    # would erase its own entry. This one is written once and never cleared, so the list
    # in settings can say what the feature did rather than only what it is still doing.
    hidden_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    is_starred: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_archived: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    user_starred: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    ever_starred: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    starred_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Set when the user saved this article by pasting its URL. Carries the Saved view,
    # access (see article_access_predicate) and the purge exemption on its own, so a
    # saved article never has to borrow a star to stay alive.
    saved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Stamped the first time the post-extraction pass ran its filters for this
    # article+user. A dedup save by another user can push a finished article back to
    # pending and re-extract it, so "extraction reached a terminal state" can happen
    # twice — without this, star/archive/mark-read would be re-applied after the user
    # had undone them. See services.saved_article_service.finalize_saved_article.
    filters_applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    dwell_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    unstar_dwell_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    link_opened: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    share_token: Mapped[str | None] = mapped_column(String(32), unique=True)
    ai_score: Mapped[float | None] = mapped_column(Float)
    # BM25 of the article against the reader's interest profile, written at fetch
    # time for every article rather than only the labeled ones. Its own column, not
    # a fallback written into ai_score: the two scorers have to stay comparable over
    # the same reader and the same profile, and every consumer picks which one it
    # means. See app.services.relevance_service for what the number is worth.
    lexical_score: Mapped[float | None] = mapped_column(Float)
    ai_summary: Mapped[str | None] = mapped_column(Text)
    # The model stopped on its output-token cap, so ai_summary ends mid-thought.
    # Kept beside the text rather than marked inside it: the summary is also served
    # over the API, and a regenerated summary just flips this back to False.
    ai_summary_truncated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    ai_context: Mapped[str | None] = mapped_column(Text)
    # Same as ai_summary_truncated, for the context.
    ai_context_truncated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    ai_filters_applied: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Relevance-score filters are waiting for this article's AI score (a label filter
    # sent it to scoring at fetch). Cleared by the AI pass, or by the fallback over the
    # basic score when the scoring never lands. See filter_service.
    relevance_filters_pending: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false())
    # The reader translates this article's feed, so the fetch left their filters for
    # the translated title. Cleared once they ran, over the translation or, when none
    # is coming, over the original. See filter_service.process_translation_filters.
    translation_filters_pending: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    # Relationships
    user: Mapped["User"] = relationship(back_populates="article_states")
    article: Mapped["Article"] = relationship(back_populates="user_states")


class ArticleAiJob(Base):
    __tablename__ = "article_ai_jobs"
    __table_args__ = (
        CheckConstraint(
            "operation IN ('scoring', 'summary', 'context', 'translation')",
            name="ck_article_ai_jobs_operation",
        ),
        CheckConstraint("status IN ('pending', 'success', 'failed', 'skipped')", name="ck_article_ai_jobs_status"),
        UniqueConstraint("article_id", "user_id", "operation", name="uq_article_ai_jobs_article_user_op"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    article_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("articles.id", ondelete="CASCADE"), nullable=False)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    operation: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="pending")
    retry_count: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_message: Mapped[str | None] = mapped_column(Text)
    job_params: Mapped[dict | None] = mapped_column(JSONB)
    # Which model actually ran the job. Written per attempt, so on a retried job
    # these describe the last attempt, i.e. the one whose output is stored.
    # NULL on rows from before the columns existed and on jobs that never got
    # as far as picking a client.
    provider: Mapped[str | None] = mapped_column(String(50), nullable=True)
    model: Mapped[str | None] = mapped_column(String(100), nullable=True)
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    article: Mapped["Article"] = relationship()
    user: Mapped["User"] = relationship()


class ArticleTranslation(Base):
    """A reader's AI translation of an article title. Never shared between readers:
    each translates with their own key and model. The original stays in articles."""
    __tablename__ = "article_translations"

    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    article_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("articles.id", ondelete="CASCADE"), primary_key=True, index=True)
    language: Mapped[str] = mapped_column(String(10), primary_key=True)
    title: Mapped[str] = mapped_column(String(1000), nullable=False)
    model: Mapped[str | None] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class AiUsageLog(Base):
    """Generic log for non-article AI operations (e.g. preference_generation)."""
    __tablename__ = "ai_usage_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    operation: Mapped[str] = mapped_column(String(50), nullable=False)
    model_slot: Mapped[str | None] = mapped_column(String(10), nullable=True)
    model: Mapped[str | None] = mapped_column(String(100), nullable=True)
    provider: Mapped[str | None] = mapped_column(String(50), nullable=True)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

class ArticleAiChat(Base):
    __tablename__ = "article_ai_chats"
    __table_args__ = (
        UniqueConstraint("user_id", "article_id", name="uq_article_ai_chats_user_article"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    article_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("articles.id", ondelete="CASCADE"), nullable=False)
    messages: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    total_input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    total_output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now())


class GeneralChatLog(Base):
    __tablename__ = "general_chat_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now())


from app.models.feed import Feed  # noqa: E402
from app.models.user import User  # noqa: E402
from app.models.label import ArticleLabel  # noqa: E402
