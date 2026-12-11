"""Recognising videos and turning them into the markup an article stores.

Lives in utils rather than beside readable extraction because both sides of the
application need it and neither should have to reach across for it: the RSS
fetcher builds a video article straight from the feed item, and readable
extraction builds one from a watch page it downloaded. Nothing here touches the
database, the network or a request, so it stays a set of pure functions.

What gets stored is a facade, never a player: a thumbnail, a link to the video's
own site, and the two ids the front end rebuilds an embed from once the reader
presses play (see ``app.js``). Until then no player is loaded and no video service
can set a cookie.

The thumbnail's ``src`` points at our own ``/img/video-thumb`` endpoint, not at the
video host, so opening an article no longer hands YouTube or Vimeo the reader's IP
and the video id before a single click. The server fetches and caches the image
(see ``video_thumb_service``); this module only builds the local URL, which keeps it
what it has always been — a set of pure functions that touch neither the network nor
the database. :func:`rewrite_thumb_srcs` does the same for content stored before this
existed, whose bodies still carry the old absolute addresses.
"""
import html as html_mod
import json
import re
from urllib.parse import parse_qsl, urlsplit

# YouTube ids are 11 characters today, Vimeo's are digits. Both are bounded rather
# than pinned to a length, because the id ends up in a URL we build and the point of
# the pattern is that nothing else can get in there.
_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,20}$")
_VIMEO_ID_RE = re.compile(r"^\d{5,15}$")
_YOUTUBE_HOSTS = {"youtube.com", "youtube-nocookie.com", "m.youtube.com", "music.youtube.com"}
_YOUTUBE_ID_PATHS = ("/shorts/", "/embed/", "/live/", "/v/")


def thumb_proxy_path(provider: str, vid: str) -> str:
    """The local URL a stored thumbnail points at, served by ``video_thumb_service``.

    The endpoint validates *provider* and *vid* the same way this module does before
    it fetches anything, so this only has to build the path, not vouch for it.
    """
    return f"/img/video-thumb/{provider}/{vid}"


def video_figure(provider: str, vid: str) -> str:
    """A video as stored in article content: thumbnail, link, and the ids to rebuild it.

    ``data-video-provider`` / ``data-video-id`` are what a player can be built from
    later without re-parsing the link. They survive our own sanitizer, which
    allowlists them on ``figure`` for exactly this reason (see
    ``readable_service._sanitize``); nh3's default attribute list drops them, which is
    why ``video_body_from_feed`` below must not be sanitized after the fact. Surviving
    sanitization also means a feed can put them in its own markup, so anything acting
    on them must validate the id rather than trust it, the same rule that applies to
    every other attribute arriving from a feed.

    The thumbnail ``src`` is our own proxy path, so it is one host (ours) rather than
    the video's; the caption's link still goes to the video on its own site.
    """
    href = (
        f"https://www.youtube.com/watch?v={vid}" if provider == "youtube"
        else f"https://vimeo.com/{vid}"
    )
    caption = "Watch on YouTube" if provider == "youtube" else "Watch on Vimeo"
    thumb = thumb_proxy_path(provider, vid)
    return (
        f'<figure data-video-provider="{provider}" data-video-id="{vid}">'
        f'<a href="{href}">'
        f'<img src="{thumb}" alt="Video thumbnail">'
        f'</a>'
        f'<figcaption>&#9654; {caption}</figcaption>'
        f'</figure>'
    )


# The two thumbnail addresses this module used to bake into stored content, before it
# served them through the proxy: YouTube's guessable per-video image, and vumbnail.com
# (a third party, not Vimeo, which is why it goes away entirely under the proxy). Both
# are matched only to pull the id back out and point the src at our endpoint instead;
# the id is re-validated on the way, since content is not to be trusted.
_YT_THUMB_SRC_RE = re.compile(
    r"^https?://img\.youtube\.com/vi/([A-Za-z0-9_-]{6,20})/[\w-]+\.jpg$"
)
_VUMBNAIL_SRC_RE = re.compile(r"^https?://(?:www\.)?vumbnail\.com/(\d{5,15})\.jpg$")
_IMG_SRC_RE = re.compile(r'(<img\b[^>]*?\bsrc=")([^"]*)(")', re.IGNORECASE)


def _proxy_src_for(src: str) -> str | None:
    """The proxy path for a legacy thumbnail *src*, or None if it is not one."""
    m = _YT_THUMB_SRC_RE.match(src)
    if m:
        return thumb_proxy_path("youtube", m.group(1))
    m = _VUMBNAIL_SRC_RE.match(src)
    if m:
        return thumb_proxy_path("vimeo", m.group(1))
    return None


def rewrite_thumb_srcs(html: str | None) -> str | None:
    """Point any baked-in video thumbnail in *html* at the proxy instead.

    New content already stores the proxy path (see :func:`video_figure`); this is for
    bodies saved before that, whose ``<img src>`` still names img.youtube.com or
    vumbnail.com. Only those two shapes are touched and only after the id validates,
    so an ordinary image in the article is left exactly as it was. Applied at render
    time (a Jinja filter), which is why it must stay cheap and must not depend on the
    surrounding figure — it rewrites the src from the src alone.
    """
    if not html:
        return html

    def repl(m: re.Match) -> str:
        proxy = _proxy_src_for(m.group(2))
        return f"{m.group(1)}{proxy}{m.group(3)}" if proxy else m.group(0)

    return _IMG_SRC_RE.sub(repl, html)


# A YouTube thumbnail by any of the addresses it reaches us under: YouTube's own image
# hosts, and our proxy path for the figures we build ourselves.
_YT_THUMB_ANY_RE = re.compile(
    r"(?:img\.youtube\.com/vi/|i\d?\.ytimg\.com/vi/|/img/video-thumb/youtube/)"
    r"([A-Za-z0-9_-]{6,20})(?![A-Za-z0-9_-])"
)
_YT_HOST_THUMB_RE = re.compile(
    r"(?:img\.youtube\.com/vi/|i\d?\.ytimg\.com/vi/)([A-Za-z0-9_-]{6,20})(?![A-Za-z0-9_-])"
)
_IMG_TAG_RE = re.compile(r'<img\b[^>]*?\bsrc="([^"]*)"[^>]*>(\s*<br\s*/?>\s*)?', re.IGNORECASE)
# The play glyph some feeds lay over a thumbnail with inline styles. Our sanitizer drops
# the styles, which leaves the glyph sitting under the picture as a link of its own.
_PLAY_OVERLAY_RE = re.compile(
    r'(<img\b[^>]*>)\s*<span>\s*(?:▶|&#9654;|&#x25b6;)\s*</span>', re.IGNORECASE
)


def drop_duplicate_video_thumbs(html: str | None) -> str | None:
    """Remove a second copy of a video's thumbnail, and a play glyph cut loose from it.

    Some WordPress feeds (Bitcoin Magazine's video posts) open an item with the YouTube
    thumbnail and then repeat the same picture as an upload of their own, named after
    the video id. Once a YouTube thumbnail has been seen, a later ``<img>`` whose src
    carries the same id is dropped, along with the line break that followed it. The id
    has to stand alone in the src (no letters or digits either side), so an unrelated
    image whose name merely contains those characters is kept.
    """
    if not html:
        return html
    html = _PLAY_OVERLAY_RE.sub(r"\1", html)
    seen: set[str] = set()

    def repl(m: re.Match) -> str:
        src = m.group(1)
        if any(re.search(rf"(?<![A-Za-z0-9]){re.escape(vid)}(?![A-Za-z0-9])", src)
               for vid in seen):
            return ""
        thumb = _YT_THUMB_ANY_RE.search(src)
        if thumb:
            seen.add(thumb.group(1))
        return m.group(0)

    return _IMG_TAG_RE.sub(repl, html)


# A link whose only content is one image, as nh3 leaves it (double-quoted attributes).
_LINKED_IMG_RE = re.compile(
    r'<a\b[^>]*?\bhref="([^"]*)"[^>]*>\s*<img\b[^>]*?\bsrc="([^"]*)"[^>]*>\s*</a>',
    re.IGNORECASE,
)


def linked_thumbs_to_video_figures(html: str | None) -> str | None:
    """Turn a feed's own "thumbnail linking to YouTube" into the figure we store videos as.

    A feed that embeds a video by hand writes a link to the watch page around the
    video's thumbnail. Left alone, clicking it leaves for YouTube and the picture loads
    from YouTube's servers. As our figure it gets the play badge, plays in the article
    and loads its thumbnail through the proxy, like a video from a YouTube feed.

    Only a link holding nothing but an image is converted, and only when the link and
    the image name the same video id, so an ordinary picture that happens to link to
    YouTube stays as the feed wrote it.
    """
    if not html:
        return html

    def repl(m: re.Match) -> str:
        target = video_target(html_mod.unescape(m.group(1)))
        # YouTube's own image hosts only: the link inside a figure we built carries
        # our proxy path, and converting that again would nest a figure in a figure.
        thumb = _YT_HOST_THUMB_RE.search(m.group(2))
        if target and target[0] == "youtube" and thumb and thumb.group(1) == target[1]:
            return video_figure("youtube", target[1])
        return m.group(0)

    return _LINKED_IMG_RE.sub(repl, html)


# Our video figure's id, or the opening tag of a link: walked in document order.
_FIGURE_OR_LINK_RE = re.compile(
    r'<figure\b[^>]*?\bdata-video-provider="youtube"[^>]*?\bdata-video-id="([^"]*)"[^>]*>'
    r'|<a\b(?![^>]*\bdata-seek=)[^>]*?\bhref="([^"]*)"[^>]*>',
    re.IGNORECASE,
)
_YT_T_RE = re.compile(r"^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s?)?$")


def _youtube_start(href: str) -> int | None:
    """Seconds from a watch link's ``t=`` (``90``, ``90s``, ``1m30s``), else None."""
    t = dict(parse_qsl(urlsplit(href).query)).get("t")
    m = _YT_T_RE.match(t or "")
    if not t or not m:
        return None
    h, mi, s = (int(g or 0) for g in m.groups())
    return h * 3600 + mi * 60 + s


def link_chapter_marks(html: str | None) -> str | None:
    """Make a feed's chapter links seek the player in the article.

    A video description in a feed lists its chapters as links to the watch page at a
    time (``watch?v=ID&t=59s``). Those that point at the video right above them get
    ``data-seek``, which ``app.js`` reads to seek the player here instead of leaving for
    YouTube; the href stays for anyone the script never reaches. The player a mark
    seeks is the nearest video above it, so a link to any other video is left alone.
    """
    if not html:
        return html
    current: str | None = None

    def repl(m: re.Match) -> str:
        nonlocal current
        if m.group(1) is not None:
            current = m.group(1)
            return m.group(0)
        href = html_mod.unescape(m.group(2))
        target = video_target(href)
        if not current or target != ("youtube", current):
            return m.group(0)
        seconds = _youtube_start(href)
        if seconds is None:
            return m.group(0)
        return m.group(0)[:-1] + f' data-seek="{seconds}">'

    return _FIGURE_OR_LINK_RE.sub(repl, html)


def tidy_feed_videos(html: str | None) -> str | None:
    """Clean up hand-embedded videos in sanitized feed content (see the three steps)."""
    return link_chapter_marks(linked_thumbs_to_video_figures(drop_duplicate_video_thumbs(html)))


def collect_video_figures(html: str) -> list[str]:
    """
    Find YouTube/Vimeo iframes in raw HTML and return replacement <figure> strings.
    Trafilatura drops iframes, so we collect replacements before extraction
    and append them to the final content.
    """
    figures = []

    for m in re.finditer(r'<iframe\b[^>]*>.*?</iframe>', html, flags=re.DOTALL | re.IGNORECASE):
        iframe = m.group(0)
        src_m = re.search(r'\bsrc=["\']([^"\']+)["\']', iframe)
        if not src_m:
            continue
        src = src_m.group(1)

        yt = re.search(r'youtube(?:-nocookie)?\.com/embed/([A-Za-z0-9_-]+)', src)
        if yt:
            figures.append(video_figure("youtube", yt.group(1)))
            continue

        vi = re.search(r'player\.vimeo\.com/video/(\d+)', src)
        if vi:
            figures.append(video_figure("vimeo", vi.group(1)))

    return figures


def video_target(url: str | None) -> tuple[str, str] | None:
    """``(provider, video_id)`` when *url* is a page whose whole content is one video.

    Only pages that *are* a video qualify. A channel, a playlist or a search result is
    an ordinary page that happens to live on the same host, and running the video
    branch on one would replace a perfectly good listing with a single thumbnail.
    """
    if not url:
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    host = (parts.hostname or "").lower().removeprefix("www.")
    path = parts.path

    if host in _YOUTUBE_HOSTS:
        vid = None
        if path == "/watch":
            vid = dict(parse_qsl(parts.query)).get("v")
        else:
            for prefix in _YOUTUBE_ID_PATHS:
                if path.startswith(prefix):
                    vid = path[len(prefix):].split("/", 1)[0]
                    break
        if vid and _YT_ID_RE.match(vid):
            return "youtube", vid
        return None

    if host == "youtu.be":
        vid = path.lstrip("/").split("/", 1)[0]
        return ("youtube", vid) if _YT_ID_RE.match(vid) else None

    if host == "vimeo.com":
        vid = path.lstrip("/").split("/", 1)[0]
        return ("vimeo", vid) if _VIMEO_ID_RE.match(vid) else None

    if host == "player.vimeo.com" and path.startswith("/video/"):
        vid = path[len("/video/"):].split("/", 1)[0]
        return ("vimeo", vid) if _VIMEO_ID_RE.match(vid) else None

    return None


# The description YouTube renders under the player, as it sits in the JSON the page
# ships for its own client. The alternation matches a JSON string body without
# backtracking: any character that is neither a quote nor a backslash, or an escape
# and whatever it escapes.
_YT_SHORT_DESC_RE = re.compile(r'"shortDescription":"((?:[^"\\]|\\.)*)"')


def youtube_full_description(html: str) -> str | None:
    """The video's whole description, or None when the page does not yield it.

    ``og:description`` is cut to about 160 characters with an ellipsis, which for a
    video is most of what there was to read. The full text is only in the payload the
    page hands its own JavaScript, so this reads it from there.

    That payload is YouTube's internal shape and carries no promise, so every failure
    path here is silent: the caller falls back to ``og:description`` and the article
    reads the way it would have without this.
    """
    m = _YT_SHORT_DESC_RE.search(html)
    if not m:
        return None
    try:
        text = json.loads(f'"{m.group(1)}"')
    except ValueError:
        return None
    text = text.strip()
    return text or None


# A chapter mark in a description: m:ss, mm:ss or h:mm:ss. The seconds field is what
# keeps this from firing on everything with a colon in it — a 16:9, a 3:2 or a 1:1 has
# no two-digit seconds to offer. What it does still catch is a clock time (10:30) and
# the occasional verse number, which become a link that seeks the video instead of
# meaning what they said. That is the accepted cost: in a video's own description a
# number of this shape is a point in the video far more often than it is anything else,
# and a seek is undone by seeking back.
_TIMESTAMP_RE = re.compile(r"(?<![\d:])(?:(\d{1,2}):)?([0-5]?\d):([0-5]\d)(?![\d:])")


def _timestamp_seconds(m: re.Match) -> int:
    return int(m.group(1) or 0) * 3600 + int(m.group(2)) * 60 + int(m.group(3))


def _timestamp_href(provider: str, vid: str, seconds: int) -> str:
    """Where a timestamp points for anyone the player never reaches."""
    if provider == "youtube":
        return f"https://www.youtube.com/watch?v={vid}&t={seconds}s"
    return f"https://vimeo.com/{vid}#t={seconds}s"


def _link_timestamps(line: str, video: tuple[str, str] | None) -> str:
    """Escape a line of description, turning chapter marks into seek links.

    ``data-seek`` is what the reader acts on: it seeks the player already on the page
    rather than opening the video somewhere else. The ``href`` is the same point on the
    site, so the mark still works where that script does not run.

    Nothing else in the text is linked. A description is mostly sponsor and affiliate
    URLs, and none of them is the article.
    """
    if not video:
        return html_mod.escape(line)
    provider, vid = video
    out, pos = [], 0
    for m in _TIMESTAMP_RE.finditer(line):
        seconds = _timestamp_seconds(m)
        out.append(html_mod.escape(line[pos:m.start()]))
        out.append(
            f'<a href="{html_mod.escape(_timestamp_href(provider, vid, seconds))}" '
            f'data-seek="{seconds}">{html_mod.escape(m.group(0))}</a>'
        )
        pos = m.end()
    out.append(html_mod.escape(line[pos:]))
    return "".join(out)


def description_paragraphs(text: str | None, video: tuple[str, str] | None = None) -> str:
    """A video description as paragraphs, with everything in it treated as text.

    Pass *video* to make chapter marks clickable; without it the whole description is
    escaped and nothing in it links anywhere.
    """
    if not text:
        return ""
    blocks = [b.strip() for b in re.split(r"\n\s*\n", text) if b.strip()]
    return "".join(
        "<p>" + "<br>".join(_link_timestamps(line, video) for line in block.split("\n")) + "</p>"
        for block in blocks
    )


def video_page_content(
    provider: str, vid: str, html: str, og_description: str | None
) -> str:
    """The stored body for a video page: the video itself, then its description."""
    full = youtube_full_description(html) if provider == "youtube" else None
    return (video_figure(provider, vid)
            + description_paragraphs(full or og_description, (provider, vid)))


def video_body_from_feed(
    url: str | None, description_text: str | None = None, feed_html: str | None = None
) -> str | None:
    """The body for a feed item that is a video, or None when it is not one.

    A YouTube feed hands over everything this needs — the video id sits in the item's
    link and the whole description in the item itself — so the article can be built
    where it arrives, with no request to the watch page at all. That page is 1.4 MB,
    and fetching it would produce this same body from a description the feed had
    already given us.

    *description_text* is the item's own text, escaped and split into paragraphs the
    way a saved video's description is, timestamps and all. Pass it only when the text
    really is text: a feed that merely links to a video writes ordinary HTML in its
    items, and escaping that would put its markup on the screen. For those,
    *feed_html* is kept as it is and the video is placed above it.

    Note the caller must not run the result through a sanitizer: this is our own
    markup, and the ids the player is built from would not survive nh3's default
    attribute list.
    """
    video = video_target(url)
    if not video:
        return None
    provider, vid = video
    if description_text is not None:
        return video_figure(provider, vid) + description_paragraphs(description_text, video)
    return video_figure(provider, vid) + (feed_html or "")
