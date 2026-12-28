"""Article bodies as plain text for a language model, and how much of one fits.

``strip_html`` folds a body into one line, which loses where paragraphs, headings
and list items begin. Here block elements become blank lines and list items get a
dash, so the model reads the article as it is laid out.
"""
import html
import re

import nh3

from app.services.relevance_service import CJK_CHARS

# The tags the patterns below lay the text out by. The rest go, their text stays.
_LAYOUT_TAGS = {
    "p", "div", "section", "article", "header", "footer", "aside", "main", "nav",
    "figure", "figcaption", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "dl",
    "dt", "dd", "li", "blockquote", "pre", "table", "thead", "tbody", "tfoot", "tr",
    "hr", "br", "td", "th",
}
_DROPPED_WITH_TEXT = {"script", "style", "template", "noscript"}
_BR_RE = re.compile(r"<br\b[^>]*>", re.I)
_LI_RE = re.compile(r"<li\b[^>]*>", re.I)
_BLOCK_RE = re.compile(
    r"</?(p|div|section|article|header|footer|aside|main|nav|figure|figcaption|"
    r"h[1-6]|ul|ol|dl|dt|dd|li|blockquote|pre|table|thead|tbody|tfoot|tr|hr)\b[^>]*>",
    re.I,
)
_CELL_RE = re.compile(r"</?(td|th)\b[^>]*>", re.I)
_TAG_RE = re.compile(r"<[^>]+>")
_SPACES_RE = re.compile(r"[ \t\r\f\v\u00a0]+")
_BLANK_LINES_RE = re.compile(r"\n{3,}")
_LONE_DASH_RE = re.compile(r"(?m)^-\n+")
# Each character of these scripts is about a token, against about four characters
# per token in English, so they count for more against the budget below.
_DENSE_RE = re.compile(rf"[{CJK_CHARS}฀-๿຀-໿ក-៿က-႟]")
DENSE_WEIGHT = 3


def html_to_text(markup: str | None) -> str:
    """Plain text with paragraphs kept: blank lines between blocks, a line break for
    ``<br>``, ``- `` before each list item. Not a sanitizer; nothing is rendered.

    A real parser first takes out comments and attributes. Stored bodies are
    sanitized, but an attribute may still hold a literal ``<!--`` or ``>``: a pattern
    would drop the text up to the next ``-->``, and thousands of them would keep it
    busy for minutes, with the whole app waiting.
    """
    if not markup:
        return ""
    text = nh3.clean(markup, tags=_LAYOUT_TAGS, attributes={"*": set()},
                     clean_content_tags=_DROPPED_WITH_TEXT)
    text = _BR_RE.sub("\n", text)
    text = _LI_RE.sub("\n\n- ", text)
    text = _BLOCK_RE.sub("\n\n", text)
    text = _CELL_RE.sub(" ", text)
    text = html.unescape(_TAG_RE.sub("", text))
    lines = (_SPACES_RE.sub(" ", line).strip() for line in text.split("\n"))
    text = _BLANK_LINES_RE.sub("\n\n", "\n".join(lines))
    # <li><p>…: the paragraph's break would leave the dash on a line of its own.
    return _LONE_DASH_RE.sub("- ", text).strip()


def unescape_snippet(snippet: str | None) -> str | None:
    """The list's snippet as plain text. The service builds it for an HTML page,
    which decodes its entities (``&nbsp;``, ``&amp;``) when it renders; a model
    would read them literally."""
    if snippet is None:
        return None
    return _SPACES_RE.sub(" ", html.unescape(snippet)).strip()


def weighted_length(text: str) -> int:
    return len(text) + (DENSE_WEIGHT - 1) * len(_DENSE_RE.findall(text))


def take_part(text: str, offset: int, budget: int) -> tuple[str, int | None]:
    """The part of ``text`` from ``offset`` that fits ``budget`` (see
    ``weighted_length``), cut after the last paragraph that fits, and where the next
    part starts (None when this one reaches the end).

    A paragraph longer than the whole budget is cut at a line break, then a space,
    then anywhere: a part never comes back empty while text remains.
    """
    rest = text[offset:]
    if weighted_length(rest) <= budget:
        return rest, None
    # The longest prefix within budget, found by walking the characters once.
    used, end = 0, 0
    for ch in rest:
        cost = DENSE_WEIGHT if _DENSE_RE.match(ch) else 1
        if used + cost > budget:
            break
        used += cost
        end += 1
    window = rest[:end]
    for sep in ("\n\n", "\n", " "):
        cut = window.rfind(sep)
        if cut > end // 4:  # don't hand back a sliver for the sake of a clean cut
            return window[:cut].rstrip(), offset + cut + len(sep)
    return window, offset + end
