"""What the MCP tools return. A whitelist: every field a model sees is named here.

Never ArticleResponse, FeedResponse or an ORM object, which carry fields that must
not reach a language model: the share token, and the feed address (a private feed
keeps its key in it). A field added to a service schema does not show up here by
itself.
"""
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class LabelRef(BaseModel):
    id: int
    name: str


class _ArticleBase(BaseModel):
    id: int
    title: str
    translated_title: str | None = Field(
        description="The title in the reader's language, when they translate this feed.")
    author: str | None
    url: str | None = Field(description="The original article on the web.")
    feed_id: int | None = Field(description="None for an article saved by URL.")
    feed_title: str | None
    published: datetime | None = Field(
        description="Publication time, or when Readfine fetched it if the feed gave none.")
    score: int | None = Field(
        description="How much this article matches the reader's interests, 0 to 100. "
                    "None when nothing has scored it.")
    score_source: Literal["ai", "basic"] | None = Field(
        description="ai: scored by the AI against the reader's interest profile. "
                    "basic: Readfine's relevance score from the reader's interest terms, "
                    "without AI, used when there is no AI score.")
    is_read: bool
    is_starred: bool
    is_archived: bool
    is_saved: bool
    labels: list[LabelRef]
    story_id: int | None = Field(
        description="Articles sharing a story_id cover the same story from different "
                    "sources. None when nothing else covered it.")


class ArticleItem(_ArticleBase):
    snippet: str | None = Field(description="The first couple of sentences.")


class ArticleList(BaseModel):
    articles: list[ArticleItem]
    total: int | None = Field(
        description="How many articles match the filters on all pages together. Only "
                    "with with_total=true, else None.")
    next_cursor: str | None = Field(
        description="Pass as `cursor`, with the same filters, for the next page. "
                    "None on the last page.")


class ArticleDetail(_ArticleBase):
    text: str = Field(description="The article body as plain text, paragraphs separated "
                                  "by blank lines. Empty when there is none.")
    offset: int = Field(description="Where in the whole text this part starts.")
    total_chars: int = Field(description="Length of the whole text.")
    truncated: bool = Field(description="True when the text goes on past this part.")
    next_offset: int | None = Field(
        description="Pass as `offset` to read on. None when this part reaches the end.")
    ai_summary: str | None = Field(
        description="The summary Readfine's AI already wrote for this reader, if any.")
    ai_context: str | None = Field(
        description="Background Readfine's AI already wrote for this reader to place "
                    "the article in context, if any.")


class FeedInfo(BaseModel):
    feed_id: int
    title: str
    folder_id: int | None
    folder_name: str | None
    unread: int = Field(description="Unread articles, each counted (stories not folded).")
    site_url: str | None = Field(description="The source's website.")
    status: str = Field(
        description="active; error (recent fetches failed, still retried); paused (an "
                    "admin paused it); disabled (stopped after repeated failures).")
    last_fetched: datetime | None
    fetch_error: str | None = Field(description="Why the last fetch failed, if it did.")


class FeedList(BaseModel):
    feeds: list[FeedInfo]
    total_feeds: int = Field(description="How many feeds matched, before the cap.")
    truncated: bool = Field(
        description="True when not all of them fit: ask again per folder (folder_id).")


class Ref(BaseModel):
    token: str = Field(description="feed:<feed_id>, folder:<folder_id> (folder:0 = feeds "
                                   "outside a folder), label:<label_id>, or any (any label).")
    name: str | None = Field(description="What the token names. None if it no longer exists.")


class FolderRef(BaseModel):
    folder_id: int
    name: str


class FolderList(BaseModel):
    folders: list[FolderRef]


class LabelItem(BaseModel):
    label_id: int
    name: str


class LabelList(BaseModel):
    labels: list[LabelItem]


class ScoreCondition(BaseModel):
    source: str = Field(description="ai, basic, or relevance (AI, else basic).")
    operator: Literal["gte", "lt"] = Field(description="gte = at least, lt = below.")
    value: float = Field(description="0 to 100.")


class SavedSearchInfo(BaseModel):
    view_id: int = Field(description="Pass to list_articles as view_id.")
    name: str
    q: str | None
    sort: str = Field(description="newest, oldest, score, or best_match (by search match).")
    read_status: str | None
    state: str | None = Field(description="starred, saved or archived: only those.")
    since_days: int | None
    score: ScoreCondition | None
    scope: list[Ref] = Field(description="Only these feeds and folders. Empty = all.")
    labels: list[Ref] = Field(description="Only articles with one of these labels.")


class SavedSearchList(BaseModel):
    saved_searches: list[SavedSearchInfo]


class FolderCount(BaseModel):
    folder_id: int | None = Field(description="None for feeds outside any folder.")
    name: str | None
    unread: int


class FeedCount(BaseModel):
    feed_id: int
    title: str
    unread: int


class LabelCount(BaseModel):
    label_id: int
    name: str
    unread: int


class Counts(BaseModel):
    stories_folded: bool = Field(
        description="Whether this reader folds stories. If so, the total, folder and "
                    "label counts count one per story; feed counts never fold.")
    unread_total: int
    unread_starred: int
    unread_saved: int
    unread_archived: int
    unread_labeled: int = Field(
        description="With any label, each article once; the labels' own counts can add "
                    "up to more.")
    folders: list[FolderCount]
    feeds: list[FeedCount] = Field(
        description="When feeds_truncated, only the feeds with the most unread.")
    feeds_truncated: bool
    labels: list[LabelCount]


class FilterCondition(BaseModel):
    field: str
    operator: str
    value: str


class FilterAction(BaseModel):
    action: str = Field(description="label, mark_read, star or archive.")
    label_id: int | None = Field(description="For a label action: the label it adds.")
    label_name: str | None


class FilterInfo(BaseModel):
    id: int
    name: str
    active: bool
    disabled_reason: str | None = Field(
        description="Why Readfine switched the filter off by itself (regex_timeout: its "
                    "regular expression was too slow). None otherwise.")
    match: Literal["AND", "OR"] = Field(description="Whether all conditions must hold, or any.")
    stop_on_match: bool = Field(description="When it matches, later filters don't run.")
    scope_include: list[Ref] = Field(description="Where it applies. Empty = all feeds.")
    scope_except: list[Ref] = Field(description="Feeds and folders left out.")
    conditions: list[FilterCondition]
    actions: list[FilterAction]


class FilterList(BaseModel):
    filters: list[FilterInfo]


class InterestProfile(BaseModel):
    basic_scoring_enabled: bool
    relevance_terms: list[str] = Field(
        description="The terms the basic score matches articles against, as the reader "
                    "set them up. Empty when there are none.")
    relevance_terms_updated: datetime | None
    ai_profile: str | None = Field(
        description="The description of the reader's interests the AI scores articles "
                    "against. None when there is none.")
    ai_profile_source: str | None = Field(
        description="manual (the reader wrote it) or auto (generated from their reading).")
    ai_profile_updated: datetime | None


class DailyReads(BaseModel):
    date: str
    count: int


class MarkResult(BaseModel):
    changed_ids: list[int] = Field(
        description="The articles this call changed. An id in none of the lists already "
                    "was in that state.")
    not_found_ids: list[int] = Field(
        description="Ids that are not an article the reader has. Nothing was done for them.")


class ReleaseResult(MarkResult):
    refused_ids: list[int] = Field(
        description="Left as they were, because the reader would lose the article: they "
                    "are not subscribed to its feed and nothing else keeps it. They can "
                    "still do it in Readfine.")


class FeedStat(BaseModel):
    feed_id: int
    title: str
    articles: int = Field(description="Articles that arrived in the period.")
    read_pct: float = Field(description="Share actually read (30+ seconds on it, or the "
                                        "original opened), percent.")
    starred_pct: float
    labeled_pct: float
    avg_seconds_read: float | None = Field(
        description="Average time on an article the reader opened.")
    avg_ai_score: int | None = Field(description="0 to 100, over AI-scored articles.")


class LabelStat(BaseModel):
    label_id: int
    name: str
    articles: int = Field(description="Labeled articles that arrived in the period.")
    read_pct: float
    starred_pct: float


class ReadingStats(BaseModel):
    days: int = Field(description="The period feeds and labels cover, in days back. Shorter than asked "
                                  "when the instance keeps articles for less.")
    timezone: str
    reading_streak_days: int = Field(description="Consecutive days with something read.")
    reads_last_7_days: list[DailyReads] = Field(
        description="Articles actually read per day, the reader's local dates.")
    most_active_hour: int | None = Field(
        description="Hour of day (0 to 23, local) the reader reads most, all time.")
    most_active_weekday: str | None = Field(description="All time.")
    avg_seconds_read: float | None = Field(description="Per article read, all time.")
    avg_hours_to_read: float | None = Field(
        description="From arrival to being read, all time.")
    labeled_unread: int = Field(description="Unread articles with a label, all time.")
    starred: int = Field(description="Starred articles, all time.")
    feeds: list[FeedStat] = Field(description="Busiest feeds first.")
    total_feeds: int = Field(description="How many feeds matched, before the cap.")
    truncated: bool = Field(
        description="True when not all of them fit: ask again per folder (folder_id).")
    labels: list[LabelStat]
