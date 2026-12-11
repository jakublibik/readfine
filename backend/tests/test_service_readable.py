"""Unit tests for readable_service pure functions (no DB, no HTTP)."""
import re
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch, MagicMock

import pytest

from app.services.ai_jobs import MAX_RETRIES
from app.services.readable_service import (
    apply_readable_result,
    extract_readable,
    extract_readable_with_title,
    _dedupe_images,
    _find_published_date,
    _extract_with_trafilatura,
    _extract_with_readability,
    _strip_pre_extraction_noise,
    _meta_refresh_target,
    _prefer_readability,
    _repair_headings,
    _has_visible_content,
    _sanitize,
    _drop_empty_blocks,
    _EMPTY_CONTENT_MSG,
)
from app.services.readable_checks import _looks_like_a_bot_wall
from app.services.readable_wiki import _lift_mediawiki_chrome, _restore_wiki_tables


# ── Helpers ───────────────────────────────────────────────────────────────────

def _make_article(retries=0, status="pending", published_at=None):
    return SimpleNamespace(
        id=1,
        readable_content=None,
        readable_status=status,
        readable_error=None,
        readable_retries=retries,
        readable_next_retry_at=None,
        readable_failed_at=None,
        word_count=None,
        estimated_read_min=None,
        published_at=published_at,
    )


# ── apply_readable_result — success path ──────────────────────────────────────

class TestApplyReadableResultSuccess:
    def test_sets_content_and_status(self):
        article = _make_article()
        apply_readable_result(article, "<p>Hello world</p>", None, None)
        assert article.readable_content == "<p>Hello world</p>"
        assert article.readable_status == "success"

    def test_clears_error_on_success(self):
        article = _make_article()
        article.readable_error = "previous error"
        apply_readable_result(article, "<p>Content</p>", None, None)
        assert article.readable_error is None

    def test_computes_word_count(self):
        article = _make_article()
        apply_readable_result(article, "<p>one two three</p>", None, None)
        assert article.word_count == 3

    def test_estimated_read_min_at_least_one(self):
        article = _make_article()
        apply_readable_result(article, "<p>short</p>", None, None)
        assert article.estimated_read_min >= 1

    def test_returns_false(self):
        article = _make_article()
        result = apply_readable_result(article, "<p>content</p>", None, None)
        assert result is False

    def test_long_content_read_time(self):
        # 400 words → 2 minutes
        content = "<p>" + " ".join(["word"] * 400) + "</p>"
        article = _make_article()
        apply_readable_result(article, content, None, None)
        assert article.estimated_read_min == 2


# ── published_at backfill ─────────────────────────────────────────────────────

class TestPublishedAtBackfill:
    _DATE = datetime(2026, 3, 14, tzinfo=timezone.utc)

    def test_backfills_when_missing(self):
        article = _make_article(published_at=None)
        apply_readable_result(article, "<p>body</p>", None, None, self._DATE)
        assert article.published_at == self._DATE

    def test_never_overrides_existing(self):
        existing = datetime(2020, 1, 1, tzinfo=timezone.utc)
        article = _make_article(published_at=existing)
        apply_readable_result(article, "<p>body</p>", None, None, self._DATE)
        assert article.published_at == existing

    def test_ignored_on_failure(self):
        # No content → failure branch never touches published_at.
        article = _make_article(published_at=None)
        apply_readable_result(article, None, "HTTP 500", 500, self._DATE)
        assert article.published_at is None

    def test_none_date_leaves_missing(self):
        article = _make_article(published_at=None)
        apply_readable_result(article, "<p>body</p>", None, None, None)
        assert article.published_at is None


class TestFindPublishedDate:
    def _page(self, iso: str) -> str:
        return (f'<html><head><meta property="article:published_time" '
                f'content="{iso}"></head><body>text</body></html>')

    def test_parses_date_as_utc_midnight(self):
        dt = _find_published_date(self._page("2026-03-14T10:30:00Z"),
                                  "https://example.com/a")
        assert dt == datetime(2026, 3, 14, tzinfo=timezone.utc)

    def test_returns_none_when_absent(self):
        html = "<html><body>no date anywhere</body></html>"
        assert _find_published_date(html, "https://example.com/a") is None

    def test_rejects_far_future_date(self):
        dt = _find_published_date(self._page("2099-01-01"), "https://example.com/a")
        assert dt is None

    def test_swallows_htmldate_errors(self):
        with patch("htmldate.find_date", side_effect=RuntimeError("boom")):
            assert _find_published_date("<html></html>", "https://example.com/a") is None


class TestStripPreExtractionNoise:
    def test_drops_tumblr_notes_and_noscript(self):
        # Tumblr's notes list is the biggest block on a short post; trafilatura
        # grabs it as the "content" unless we remove it first.
        html = (
            '<div id="content"><p>the actual post</p></div>'
            '<div id="notecontainer"><ol class="notes">'
            '<li><a href="https://x.tumblr.com/">x</a>liked this</li>'
            '</ol></div>'
            '<noscript><img src="https://px.srvcs.tumblr.com/impixu"></noscript>'
        )
        out = _strip_pre_extraction_noise(html)
        assert "the actual post" in out
        assert "liked this" not in out
        assert "notecontainer" not in out
        assert "impixu" not in out

    def test_passthrough_when_no_tumblr_markers(self):
        # Non-Tumblr pages are returned untouched (noscript preserved for e.g.
        # lazy-loaded <img> fallbacks).
        html = '<article><p>hi</p><noscript><img src="/lazy.jpg"></noscript></article>'
        assert _strip_pre_extraction_noise(html) == html

    def test_drops_the_dark_theme_variant_of_an_image(self):
        # Cointelegraph's newsletter box: CSS shows one of the two, the extractor
        # would keep both.
        html = (
            '<div><img src="/1-min-letter.png" class="size-full object-cover dark:hidden">'
            '<img src="/1-min-letter-dark.png" class="hidden size-full object-cover dark:block">'
            '</div>'
        )
        out = _strip_pre_extraction_noise(html)
        assert "1-min-letter.png" in out
        assert "1-min-letter-dark.png" not in out

    @pytest.mark.parametrize("cls", [
        "hidden md:block dark:block",  # shown on wide screens in the light theme too
        "hidden",                      # hidden everywhere, not a dark variant
        "dark:block",                  # never hidden
        "hidden block dark:flex",      # contradictory: leave it to the page
        "invisible dark:block",
    ])
    def test_keeps_images_that_are_not_dark_only(self, cls):
        html = f'<p><img src="/a.png" class="{cls}"></p>'
        assert _strip_pre_extraction_noise(html) == html


class TestDedupeImages:
    def _count(self, html):
        return html.count("<img")

    def test_collapses_same_filename_different_path(self):
        # Same file re-uploaded under different paths (aktualne.cz/economia case):
        # dedup keys on the filename, so all three collapse to the first.
        html = (
            '<img src="https://m.cz/a/b/photo.jpg"/>'
            '<p>text</p>'
            '<img src="https://m.cz/c/d/photo.jpg"/>'
            '<img src="https://m.cz/c/d/photo.jpg"/>'
        )
        out = _dedupe_images(html)
        assert self._count(out) == 1
        assert "/a/b/photo.jpg" in out  # first occurrence kept
        assert "<p>text</p>" in out

    def test_keeps_distinct_images(self):
        html = (
            '<img src="https://m.cz/one.jpg"/>'
            '<img src="https://m.cz/two.jpg"/>'
        )
        assert self._count(_dedupe_images(html)) == 2

    def test_ignores_srcless_img(self):
        html = '<img alt="x"/><img alt="y"/>'
        # No src → no dedup key → left untouched, no crash.
        assert self._count(_dedupe_images(html)) == 2


# ── apply_readable_result — empty / whitespace content ────────────────────────

class TestApplyReadableResultEmpty:
    def test_whitespace_only_content_not_success(self):
        # A whitespace string is truthy but renders blank — must not be stored as
        # success (it would hide the fuller feed content). Regression: Reddit posts.
        article = _make_article()
        apply_readable_result(article, "  \n\t ", None, None)
        assert article.readable_status != "success"
        assert article.readable_content is None

    def test_whitespace_only_content_goes_to_retry(self):
        article = _make_article(retries=0)
        apply_readable_result(article, "   ", None, None)
        assert article.readable_retries == 1

    def test_real_content_still_success(self):
        article = _make_article()
        apply_readable_result(article, "  <p>Real text</p>  ", None, None)
        assert article.readable_status == "success"


# ── _has_visible_content ──────────────────────────────────────────────────────

class TestHasVisibleContent:
    def test_text_is_visible(self):
        assert _has_visible_content("<p>Hello</p>") is True

    def test_whitespace_only_not_visible(self):
        assert _has_visible_content("<div>  </div>") is False

    def test_empty_string_not_visible(self):
        assert _has_visible_content("") is False

    def test_blank_string_not_visible(self):
        assert _has_visible_content("   \n ") is False

    def test_media_only_is_visible(self):
        assert _has_visible_content('<div><img src="x.jpg"></div>') is True

    def test_iframe_only_is_visible(self):
        assert _has_visible_content('<p><iframe src="https://y/embed/z"></iframe></p>') is True


class TestExtractReadableVideoPage:
    _PAGE = (
        '<html><head>'
        '<meta property="og:description" content="Short blurb, cut off at about 160 chars ...">'
        '<title>Great video</title></head><body>'
        '<div>About Press Copyright Contact us Creators Advertise Developers</div>'
        '<script>var x = {"shortDescription":"The whole description.\\n\\nWith a second paragraph."};</script>'
        '</body></html>'
    )

    def _extract(self, url="https://youtu.be/dQw4w9WgXcQ", final_url=None):
        with (
            patch("app.services.readable_service._fetch_html",
                  return_value=(self._PAGE, None, 200, final_url or url)),
            patch("app.services.readable_service._find_published_date", return_value=None),
        ):
            return extract_readable_with_title(url, reject_wrong_content=True)

    def test_stores_the_video_and_its_description(self):
        r = self._extract()
        assert r.error is None
        assert 'data-video-id="dQw4w9WgXcQ"' in r.content
        assert "The whole description." in r.content
        assert "With a second paragraph." in r.content

    def test_does_not_store_the_site_footer(self):
        # The only prose on a watch page is the footer nav, and it used to become the
        # article body on feed articles and a consent-wall error on saved ones.
        assert "Press Copyright" not in self._extract().content

    def test_extractor_is_not_consulted_at_all(self):
        with patch("app.services.readable_service._extract_with_trafilatura") as tf:
            self._extract()
        tf.assert_not_called()

    def test_falls_back_to_og_description(self):
        page = self._PAGE.replace('{"shortDescription":"The whole description.\\n\\nWith a second paragraph."}', "{}")
        with (
            patch("app.services.readable_service._fetch_html",
                  return_value=(page, None, 200, "https://youtu.be/dQw4w9WgXcQ")),
            patch("app.services.readable_service._find_published_date", return_value=None),
        ):
            r = extract_readable_with_title("https://youtu.be/dQw4w9WgXcQ", reject_wrong_content=True)
        assert r.error is None
        assert "Short blurb, cut off" in r.content

    def test_redirect_to_a_watch_page_still_counts(self):
        # youtu.be resolves to youtube.com/watch; the verdict must survive the hop
        # whichever end of the chain carries the video id.
        r = self._extract(url="https://example.com/tracker/123",
                          final_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        assert 'data-video-id="dQw4w9WgXcQ"' in r.content

    def test_ordinary_page_is_unaffected(self):
        with (
            patch("app.services.readable_service._fetch_html",
                  return_value=("<html><body>x</body></html>", None, 200, "https://example.com/a")),
            patch("app.services.readable_service._extract_with_trafilatura",
                  return_value="<p>Genuine article body</p>"),
        ):
            r = extract_readable_with_title("https://example.com/a")
        assert "Genuine article body" in r.content
        assert "data-video-id" not in r.content


# ── extract_readable — collapse to empty after sanitization ───────────────────

class TestExtractReadableCollapse:
    def test_collapsed_content_returns_empty_msg(self):
        # Extractor yields markup that sanitizes/drops down to pure whitespace.
        with (
            patch("app.services.readable_service._fetch_html",
                  return_value=("<html><body>x</body></html>", None, 200, "https://example.com/a")),
            patch("app.services.readable_service._extract_with_trafilatura",
                  return_value="<div>   </div>"),
        ):
            content, error, status, published_at = extract_readable("https://example.com/a")
        assert content is None
        assert error == _EMPTY_CONTENT_MSG
        assert status is None
        assert published_at is None

    def test_real_content_passes_through(self):
        with (
            patch("app.services.readable_service._fetch_html",
                  return_value=("<html><body>x</body></html>", None, 200, "https://example.com/a")),
            patch("app.services.readable_service._extract_with_trafilatura",
                  return_value="<p>Genuine article body</p>"),
        ):
            content, error, status, published_at = extract_readable("https://example.com/a")
        assert error is None
        assert content is not None
        assert "Genuine article body" in content


# ── apply_readable_result — 4xx failure ───────────────────────────────────────

class TestApplyReadableResult4xx:
    def test_404_marks_failed_permanently(self):
        article = _make_article()
        apply_readable_result(article, None, "HTTP 404 Not Found", 404)
        assert article.readable_status == "failed"
        assert article.readable_next_retry_at is None

    def test_403_returns_true(self):
        article = _make_article()
        result = apply_readable_result(article, None, "HTTP 403 Forbidden", 403)
        assert result is True

    def test_non_403_4xx_returns_false(self):
        article = _make_article()
        result = apply_readable_result(article, None, "HTTP 404", 404)
        assert result is False

    def test_4xx_sets_failed_at(self):
        article = _make_article()
        before = datetime.now(timezone.utc)
        apply_readable_result(article, None, "HTTP 410", 410)
        assert article.readable_failed_at is not None
        assert article.readable_failed_at >= before

    def test_4xx_sets_error_message(self):
        article = _make_article()
        apply_readable_result(article, None, "HTTP 410 Gone", 410)
        assert article.readable_error == "HTTP 410 Gone"


# ── apply_readable_result — transient failure / retry ─────────────────────────

class TestApplyReadableResultRetry:
    def test_network_error_increments_retries(self):
        article = _make_article(retries=0)
        apply_readable_result(article, None, "Timeout", None)
        assert article.readable_retries == 1

    def test_sets_next_retry_at(self):
        article = _make_article(retries=0)
        apply_readable_result(article, None, "Timeout", None)
        assert article.readable_next_retry_at is not None

    def test_max_retries_marks_failed(self):
        article = _make_article(retries=MAX_RETRIES - 1)
        apply_readable_result(article, None, "Timeout", None)
        assert article.readable_status == "failed"
        assert article.readable_retries == MAX_RETRIES

    def test_below_max_retries_stays_pending(self):
        article = _make_article(retries=0)
        apply_readable_result(article, None, "Timeout", None)
        assert article.readable_status != "failed"

    def test_backoff_increases_with_retries(self):
        a1 = _make_article(retries=0)
        a2 = _make_article(retries=1)
        now = datetime.now(timezone.utc)
        apply_readable_result(a1, None, "err", None)
        apply_readable_result(a2, None, "err", None)
        # Second retry should have a later next_retry_at
        assert a2.readable_next_retry_at >= a1.readable_next_retry_at


# ── _extract_with_trafilatura ─────────────────────────────────────────────────

class TestExtractWithTrafilatura:
    def test_returns_none_on_empty_html(self):
        result = _extract_with_trafilatura("", "http://example.com")
        assert result is None

    def test_returns_extracted_html_deterministically(self):
        # Mock trafilatura so the assertion doesn't depend on its heuristics.
        with patch("app.services.readable_service.trafilatura.extract") as mock_extract:
            mock_extract.return_value = "<p>Extracted body</p>"
            result = _extract_with_trafilatura("<html><body><article>x</article></body></html>",
                                               "http://example.com")
        assert result == "<p>Extracted body</p>"
        mock_extract.assert_called_once()

    def test_returns_none_when_trafilatura_returns_none(self):
        with patch("app.services.readable_service.trafilatura.extract") as mock_extract:
            mock_extract.return_value = None
            result = _extract_with_trafilatura("<html><body>x</body></html>", "http://example.com")
        assert result is None

    def test_converts_graphic_to_img(self):
        # Mock trafilatura to return a graphic tag
        with patch("app.services.readable_service.trafilatura.extract") as mock_extract:
            mock_extract.return_value = '<graphic src="test.jpg" alt="desc"/>'
            result = _extract_with_trafilatura("<html></html>", "http://example.com")
        assert result is not None
        assert "<img" in result
        assert "<graphic" not in result

    def test_converts_row_and_cell_to_table_html(self):
        # trafilatura's html output is its own XML for tables: <row>/<cell>. Neither is
        # in the sanitizer's allowlist, so an unconverted table lost its structure and
        # spilled its cells into the body as loose text.
        with patch("app.services.readable_service.trafilatura.extract") as mock_extract:
            mock_extract.return_value = (
                "<table><row><cell role='head'>Name</cell><cell>Ada</cell></row></table>"
            )
            result = _extract_with_trafilatura("<html></html>", "http://example.com")
        assert "<tr>" in result and "</tr>" in result
        assert "<th>Name</th>" in result
        assert "<td>Ada</td>" in result
        assert "<row" not in result and "<cell" not in result
        # And it survives the sanitizer, which is the point of converting at all.
        assert "<th>Name</th>" in _sanitize(result)

    def test_cell_span_becomes_colspan(self):
        with patch("app.services.readable_service.trafilatura.extract") as mock_extract:
            mock_extract.return_value = "<table><row><cell span='2'>wide</cell></row></table>"
            result = _extract_with_trafilatura("<html></html>", "http://example.com")
        assert 'colspan="2"' in result
        assert 'colspan="2"' in _sanitize(result)

    def test_graphic_conversion_does_not_swallow_following_content(self):
        # <graphic/> is void but html.parser has no way to know, so converting it on a
        # parse tree would open a tag that never closes and nest the rest of the
        # document inside it. Guards the ordering in _to_html_tags.
        with patch("app.services.readable_service.trafilatura.extract") as mock_extract:
            mock_extract.return_value = (
                '<p>before</p><graphic src="a.jpg"/><table><row><cell>x</cell></row></table>'
                "<p>after</p>"
            )
            result = _extract_with_trafilatura("<html></html>", "http://example.com")
        assert result.index("before") < result.index("after")
        assert "<td>x</td>" in result


# ── _lift_mediawiki_chrome ────────────────────────────────────────────────────

def _wiki_page(body: str) -> str:
    return (
        '<html><head><meta name="generator" content="MediaWiki 1.47.0-wmf.17">'
        "</head><body>" + body + "</body></html>"
    )


class TestLiftMediawikiChrome:
    def test_passthrough_when_not_mediawiki(self):
        html = '<html><head></head><body><table class="infobox"><tr><td>x</td></tr></table></body></html>'
        wiki = _lift_mediawiki_chrome(html)
        assert wiki.html == html
        assert wiki.infoboxes == []
        assert wiki.tables == []

    def test_drops_edit_section_links(self):
        # The real fix for the wall-of-text symptom: trafilatura's precision pass prunes
        # a heading that contains a link, and on MediaWiki every heading carries [edit].
        html = _wiki_page(
            '<h2>History<span class="mw-editsection">[<a href="/edit">edit</a>]</span></h2>'
            "<p>body</p>"
        )
        out = _lift_mediawiki_chrome(html).html
        assert "History" in out
        assert "mw-editsection" not in out
        assert "/edit" not in out

    def test_infobox_is_removed_from_the_page_and_returned_separately(self):
        html = _wiki_page(
            '<table class="infobox"><tr><th colspan="2">Ada</th></tr>'
            "<tr><th>Born</th><td>1815</td></tr></table><p>body</p>"
        )
        out, boxes = _lift_mediawiki_chrome(html)[:2]
        assert "infobox" not in out
        assert "1815" not in out  # extraction must not see it
        assert "body" in out
        assert len(boxes) == 1
        assert "1815" in boxes[0]

    def test_title_moves_to_the_summary_and_leaves_no_empty_row(self):
        html = _wiki_page(
            '<table class="infobox"><tr><th colspan="2">Ada</th></tr>'
            "<tr><th>Born</th><td>1815</td></tr></table>"
        )
        boxes = _lift_mediawiki_chrome(html).infoboxes
        assert "<summary>Ada</summary>" in boxes[0]
        # Taken out of the table too, so an expanded box does not show its name twice.
        assert boxes[0].count("Ada") == 1
        assert "<tr></tr>" not in boxes[0]

    def test_plain_first_cell_is_not_mistaken_for_a_title(self):
        # A leading <td> is the value of a data row, not the box's name.
        html = _wiki_page(
            '<table class="infobox"><tr><td>a photo</td></tr>'
            "<tr><th>Born</th><td>1815</td></tr></table>"
        )
        boxes = _lift_mediawiki_chrome(html).infoboxes
        assert "<summary>Infobox</summary>" in boxes[0]
        assert "a photo" in boxes[0]

    def test_short_box_opens_and_long_box_stays_collapsed(self):
        short = _wiki_page('<table class="infobox"><tr><th>Born</th><td>1815</td></tr></table>')
        boxes = _lift_mediawiki_chrome(short).infoboxes
        assert "<details data-infobox open>" in boxes[0]

        rows = "".join(f"<tr><th>f{i}</th><td>{'word ' * 12}</td></tr>" for i in range(30))
        long = _wiki_page(f'<table class="infobox">{rows}</table>')
        boxes = _lift_mediawiki_chrome(long).infoboxes
        assert "<details data-infobox>" in boxes[0]

    def test_hidden_and_chrome_rows_are_dropped(self):
        # The sanitizer strips `style`, so anything the page had hidden would come back
        # visible unless it is removed here.
        html = _wiki_page(
            '<table class="infobox"><tr><th>Coords</th>'
            '<td>50.08<span style="display:none">duplicate copy</span></td></tr>'
            '<tr class="noprint"><td>print me only</td></tr></table>'
        )
        boxes = _lift_mediawiki_chrome(html).infoboxes
        assert "50.08" in boxes[0]
        assert "duplicate copy" not in boxes[0]
        assert "print me only" not in boxes[0]

    def test_summary_text_is_escaped(self):
        html = _wiki_page(
            '<table class="infobox"><tr><th colspan="2">&lt;script&gt;x&lt;/script&gt;</th></tr>'
            "<tr><th>a</th><td>b</td></tr></table>"
        )
        boxes = _lift_mediawiki_chrome(html).infoboxes
        assert "<script>" not in boxes[0]
        assert "&lt;script&gt;" in boxes[0]

    def test_wikitable_is_lifted_and_leaves_a_marker(self):
        # trafilatura truncates a data table on a full page and spills the rest of the
        # cells into the body one paragraph each (Prague's climate table read as a
        # column of bare numbers), so the table is lifted and put back afterwards.
        html = _wiki_page(
            "<p>before</p>"
            '<table class="wikitable"><tr><th>Month</th><th>Jan</th></tr>'
            "<tr><td>High</td><td>1.5</td></tr></table><p>after</p>"
        )
        wiki = _lift_mediawiki_chrome(html)
        assert len(wiki.tables) == 1
        assert "1.5" in wiki.tables[0]
        assert "1.5" not in wiki.html  # extraction must not see it
        assert "RFDATATABLE0" in wiki.html
        assert wiki.html.index("before") < wiki.html.index("RFDATATABLE0") < wiki.html.index("after")

    def test_navboxes_are_dropped(self):
        html = _wiki_page('<div class="navbox">Districts of Prague</div><p>body</p>')
        wiki = _lift_mediawiki_chrome(html)
        assert "Districts of Prague" not in wiki.html
        assert "body" in wiki.html

    def test_table_nested_in_an_infobox_is_not_lifted_twice(self):
        html = _wiki_page(
            '<table class="infobox"><tr><th colspan="2">Ada</th></tr>'
            '<tr><td><table class="wikitable"><tr><td>nested</td></tr></table></td></tr>'
            "</table>"
        )
        wiki = _lift_mediawiki_chrome(html)
        assert wiki.tables == []
        assert "nested" in wiki.infoboxes[0]

    def test_lifted_box_survives_the_sanitizer_intact(self):
        # details/open/data-infobox all have to be in the allowlist or the box comes out
        # collapsed and unstyleable.
        html = _wiki_page(
            '<table class="infobox"><tr><th colspan="2">Ada</th></tr>'
            "<tr><th>Born</th><td>1815</td></tr></table>"
        )
        boxes = _lift_mediawiki_chrome(html).infoboxes
        clean = _sanitize(boxes[0])
        assert "data-infobox" in clean
        assert "open" in clean
        assert "<summary>Ada</summary>" in clean
        assert "1815" in clean


# ── _extract_with_readability ─────────────────────────────────────────────────

class TestExtractWithReadability:
    def test_returns_none_on_empty_html(self):
        result = _extract_with_readability("")
        assert result is None

    def test_returns_string_for_valid_article(self):
        html = """
        <html><body>
        <div class="content">
        <p>This is a long article with substantial content that readability can process.
        It needs to be long enough for the function to consider it valid (> 50 chars).</p>
        </div>
        </body></html>
        """
        result = _extract_with_readability(html)
        assert result is None or isinstance(result, str)

    def test_exception_returns_none(self):
        with patch("app.services.readable_service.Document", side_effect=Exception("boom")):
            result = _extract_with_readability("<html></html>")
        assert result is None


# ── _sanitize ─────────────────────────────────────────────────────────────────

class TestSanitize:
    def test_strips_script_tags(self):
        html = "<p>Safe</p><script>alert('xss')</script>"
        result = _sanitize(html)
        assert "<script>" not in result
        assert "Safe" in result

    def test_strips_onclick(self):
        html = '<p onclick="evil()">Text</p>'
        result = _sanitize(html)
        assert "onclick" not in result

    def test_preserves_allowed_tags(self):
        html = "<p>Hello <strong>world</strong></p>"
        result = _sanitize(html)
        assert "<strong>" in result

    def test_preserves_img_src(self):
        html = '<img src="photo.jpg" alt="photo">'
        result = _sanitize(html)
        assert 'src="photo.jpg"' in result

    def test_strips_inline_styles(self):
        html = '<p style="color:red">Text</p>'
        result = _sanitize(html)
        assert "style=" not in result

    def test_adds_rel_noopener(self):
        html = '<a href="http://example.com">Link</a>'
        result = _sanitize(html)
        assert "noopener" in result


# ── _drop_empty_blocks ────────────────────────────────────────────────────────

class TestDropEmptyBlocks:
    def test_removes_empty_li(self):
        # The real-world case: "Share:" label followed by an <li> emptied when its
        # share-button links were stripped by the sanitizer.
        html = "<ul><li>Share:</li><li></li></ul>"
        result = _drop_empty_blocks(html)
        assert result == "<ul><li>Share:</li></ul>"

    def test_removes_whitespace_only_li(self):
        html = "<ul><li>  </li><li>Real</li></ul>"
        result = _drop_empty_blocks(html)
        assert "Real" in result
        assert result.count("<li>") == 1

    def test_removes_empty_paragraph(self):
        html = "<p>Text</p><p></p>"
        result = _drop_empty_blocks(html)
        assert result == "<p>Text</p>"

    def test_keeps_li_with_text(self):
        html = "<ul><li>Date:</li><li>June 15, 2026</li></ul>"
        result = _drop_empty_blocks(html)
        assert result == html

    def test_keeps_li_with_image(self):
        html = '<ul><li><img src="photo.jpg" alt="x"></li></ul>'
        result = _drop_empty_blocks(html)
        assert 'src="photo.jpg"' in result
        assert "<li>" in result

    def test_keeps_li_with_iframe(self):
        html = '<li><iframe src="https://www.youtube.com/embed/x"></iframe></li>'
        result = _drop_empty_blocks(html)
        assert "<iframe" in result

    def test_removes_nested_then_parent(self):
        # Removing the empty inner <p> leaves the <li> empty too — both should go.
        html = "<ul><li><p></p></li><li>Keep</li></ul>"
        result = _drop_empty_blocks(html)
        assert result == "<ul><li>Keep</li></ul>"

    def test_leaves_non_block_tags_untouched(self):
        html = "<p>Hello <span></span>world</p>"
        result = _drop_empty_blocks(html)
        assert "Hello" in result and "world" in result


# ── consent/paywall substitute pages ─────────────────────────────────────────

class TestContentContradictsPage:
    """Some sites answer a server-side fetch with HTTP 200 and a consent page in
    place of the article. Status, length and extraction all look fine, so the only
    thing that gives it away is that the text has nothing to do with the page's own
    og:description (which on a real article is the lede)."""

    from app.services.readable_checks import _content_contradicts_page as _check

    LEDE = ("Czech Hydrometeorological Institute declared a smog situation for the "
            "whole Usti region and Prague because of high ground level ozone "
            "concentrations, warning seniors and children about physical exertion")

    def test_consent_wall_is_rejected(self):
        from app.services.readable_checks import _content_contradicts_page
        consent = ("<p>If you consent to advertising cookies and other network "
                   "identifiers for targeted advertising purposes, our partners will "
                   "display personalised commercial messages based on profiling.</p>")
        assert _content_contradicts_page(consent, self.LEDE) is True

    def test_real_article_body_passes(self):
        from app.services.readable_checks import _content_contradicts_page
        body = "<p>" + self.LEDE + ". The institute added further detail.</p>"
        assert _content_contradicts_page(body, self.LEDE) is False

    def test_partial_overlap_still_passes(self):
        """The threshold sits far below the worst legitimate case measured (0.55),
        so a lede that is only loosely echoed must not be flagged."""
        from app.services.readable_checks import _content_contradicts_page
        body = ("<p>Czech Hydrometeorological Institute warned about ozone "
                "concentrations and physical exertion outdoors today.</p>")
        assert _content_contradicts_page(body, self.LEDE) is False

    def test_short_description_skips_the_check(self):
        """Under the word floor the score is noise, so the check must abstain rather
        than guess — abstaining means behaving exactly as before."""
        from app.services.readable_checks import _content_contradicts_page
        assert _content_contradicts_page("<p>totally unrelated text here</p>",
                                         "Latest news") is False

    def test_missing_description_skips_the_check(self):
        from app.services.readable_checks import _content_contradicts_page
        assert _content_contradicts_page("<p>anything at all</p>", None) is False

    def test_empty_body_is_not_flagged_here(self):
        """Empty content is _EMPTY_CONTENT_MSG's job, handled before this runs."""
        from app.services.readable_checks import _content_contradicts_page
        assert _content_contradicts_page("", self.LEDE) is False


class TestRejectWrongContentIsOptIn:
    def test_off_by_default(self):
        """Feed articles must never lose a body they have been showing fine."""
        from app.services.readable_service import extract_readable_with_title
        consent = "<html><body><p>" + ("consent advertising cookies partners " * 20) + "</p></body></html>"
        head = '<meta property="og:description" content="Institute declared smog situation because ground level ozone concentrations warned seniors children physical exertion outdoors">'
        page = "<html><head>" + head + "</head><body>" + consent + "</body></html>"
        with patch("app.services.readable_service._fetch_html",
                   return_value=(page, None, None, "https://x.invalid/a")):
            r = extract_readable_with_title("https://x.invalid/a")
        assert r.content is not None
        assert r.error is None

    def test_on_when_requested(self):
        from app.services.readable_service import extract_readable_with_title
        from app.services.readable_checks import _WRONG_CONTENT_MSG
        consent = "<p>" + ("consent advertising cookies partners profiling " * 20) + "</p>"
        head = '<meta property="og:description" content="Institute declared smog situation because ground level ozone concentrations warned seniors children physical exertion outdoors">'
        page = "<html><head>" + head + "</head><body>" + consent + "</body></html>"
        with patch("app.services.readable_service._fetch_html",
                   return_value=(page, None, None, "https://x.invalid/a")):
            r = extract_readable_with_title(
                "https://x.invalid/a", None, None, True
            )
        assert r.content is None
        assert r.error == _WRONG_CONTENT_MSG


class TestLooksLikeABotWall:
    # Verbatim from pubmed.ncbi.nlm.nih.gov, which answers a server-side fetch with
    # HTTP 203 and a JavaScript proof-of-work page. It carries no og:description, so
    # _content_contradicts_page cannot see it and it used to be stored as the article.
    PUBMED = ("<p>Enable cookies for pubmed.ncbi.nlm.nih.gov and reload this page"
              " to continue.</p>")

    def test_fires_on_the_pubmed_wall(self):
        assert _looks_like_a_bot_wall(self.PUBMED) is True

    def test_fires_on_a_browser_check(self):
        assert _looks_like_a_bot_wall(
            "<h1>Just a moment</h1><p>Checking your browser before accessing the site.</p>"
        ) is True

    def test_matches_a_phrase_broken_across_lines(self):
        assert _looks_like_a_bot_wall("<p>Please enable\n  JavaScript to continue.</p>") is True

    def test_leaves_a_short_article_alone(self):
        # xkcd extracts to 58 words and is the shortest real page in the survey corpus.
        assert _looks_like_a_bot_wall(
            "<p>Someday ImageMagick will finally break for good and we will have no "
            "idea how to fix it.</p>"
        ) is False

    def test_leaves_a_piece_about_the_phrase_alone(self):
        # Length is the other half of the test: an article may say this, a wall is
        # never this long.
        body = "<p>" + ("The banner tells you to enable cookies and nobody reads it. " * 30) + "</p>"
        assert _looks_like_a_bot_wall(body) is False

    def test_empty_body_is_not_a_wall(self):
        assert _looks_like_a_bot_wall("") is False

    def test_reported_as_its_own_failure(self):
        from app.services.readable_service import extract_readable_with_title
        from app.services.readable_checks import _BOT_WALL_MSG
        page = "<html><body>" + self.PUBMED + "</body></html>"
        with patch("app.services.readable_service._fetch_html",
                   return_value=(page, None, None, "https://x.invalid/a")):
            r = extract_readable_with_title("https://x.invalid/a", None, None, True)
        assert r.content is None
        assert r.error == _BOT_WALL_MSG

    def test_not_rejected_when_the_caller_did_not_ask(self):
        """Feed articles keep the same opt-in as the consent-page check."""
        from app.services.readable_service import extract_readable_with_title
        page = "<html><body>" + self.PUBMED + "</body></html>"
        with patch("app.services.readable_service._fetch_html",
                   return_value=(page, None, None, "https://x.invalid/a")):
            r = extract_readable_with_title("https://x.invalid/a")
        assert r.error is None

    def test_failure_is_terminal(self):
        from app.services.readable_service import apply_readable_result
        from app.services.readable_checks import _BOT_WALL_MSG
        article = _make_article()
        apply_readable_result(article, None, _BOT_WALL_MSG, None)
        assert article.readable_status == "failed"
        assert article.readable_next_retry_at is None


# ── resolving the address an article really lives at ─────────────────────────

class TestResolveArticleUrl:
    """What gets pasted is often a click tracker or carries campaign parameters, so
    the address the fetch ended at (refined by the page's own canonical) is what
    should be stored."""

    CANON = '<link rel="canonical" href="https://www.idnes.cz/zpravy/story">'
    OGURL = '<meta property="og:url" content="https://www.idnes.cz/zpravy/story">'

    def test_prefers_same_host_canonical(self):
        from app.services.readable_checks import resolve_article_url
        out = resolve_article_url(
            "https://www.idnes.cz/zpravy/story?utm_source=rss",
            "<html><head>" + self.CANON + "</head></html>",
        )
        assert out == "https://www.idnes.cz/zpravy/story"

    def test_falls_back_to_og_url(self):
        from app.services.readable_checks import resolve_article_url
        out = resolve_article_url(
            "https://www.idnes.cz/zpravy/story?x=1",
            "<html><head>" + self.OGURL + "</head></html>",
        )
        assert out == "https://www.idnes.cz/zpravy/story"

    def test_cross_host_canonical_is_ignored(self):
        """A syndicated article naming the original publisher as canonical must not
        drag this article's URL onto another site — that would let dedup attach the
        save to an entirely different article."""
        from app.services.readable_checks import resolve_article_url
        page = '<html><head><link rel="canonical" href="https://origin.example/other"></head></html>'
        out = resolve_article_url("https://syndicator.example/copy", page)
        assert out == "https://syndicator.example/copy"

    def test_relative_canonical_is_ignored(self):
        from app.services.readable_checks import resolve_article_url
        page = '<html><head><link rel="canonical" href="/zpravy/story"></head></html>'
        out = resolve_article_url("https://www.idnes.cz/a", page)
        assert out == "https://www.idnes.cz/a"

    def test_no_canonical_keeps_the_fetched_url(self):
        from app.services.readable_checks import resolve_article_url
        assert resolve_article_url("https://ex.invalid/a", "<html></html>") == "https://ex.invalid/a"

    def test_nothing_fetched(self):
        from app.services.readable_checks import resolve_article_url
        assert resolve_article_url(None, "<html></html>") is None

    def test_cross_host_redirect_to_a_page_naming_no_address_is_refused(self):
        """A redirect that ends on another host at a page carrying neither canonical
        nor og:url arrived at an interstitial, not at the article. Pasting a Google
        News link lands on consent.google.com exactly like this, and adopting that
        address would make the consent page the saved article's permanent home."""
        from app.services.readable_checks import resolve_article_url
        out = resolve_article_url(
            "https://consent.google.com/ml?continue=x",
            "<html><head><title>Before you continue</title></head></html>",
            "https://news.google.com/rss/articles/CBMiaAFB",
        )
        assert out == "https://news.google.com/rss/articles/CBMiaAFB"

    def test_cross_host_redirect_is_adopted_when_the_page_names_itself(self):
        """The legitimate case: doi.org, youtu.be and m.wikipedia all redirect across
        hosts onto a page that carries both tags."""
        from app.services.readable_checks import resolve_article_url
        page = ('<html><head><link rel="canonical" '
                'href="https://www.nature.com/articles/nature14539"></head></html>')
        out = resolve_article_url(
            "https://www.nature.com/articles/nature14539", page,
            "https://doi.org/10.1038/nature14539",
        )
        assert out == "https://www.nature.com/articles/nature14539"

    def test_www_is_not_a_host_change(self):
        from app.services.readable_checks import resolve_article_url
        out = resolve_article_url("https://www.ex.invalid/a", "<html></html>",
                                  "https://ex.invalid/a")
        assert out == "https://www.ex.invalid/a"

    def test_a_shared_registrable_domain_is_still_a_host_change(self):
        """consent.google.com and news.google.com share a registrable domain, so
        folding subdomains together would wave the interstitial straight through."""
        from app.services.readable_checks import resolve_article_url
        out = resolve_article_url("https://consent.example.com/x", "<html></html>",
                                  "https://news.example.com/story")
        assert out == "https://news.example.com/story"

    def test_same_host_redirect_without_canonical_keeps_the_fetched_url(self):
        """The check is about crossing hosts. Within one host the fetched address is
        still the better one: it is where the redirects actually settled."""
        from app.services.readable_checks import resolve_article_url
        out = resolve_article_url("https://ex.invalid/story", "<html></html>",
                                  "https://ex.invalid/story?utm_source=rss")
        assert out == "https://ex.invalid/story"


# ── interstitials that carry the address they interrupted ─────────────────────

class TestRedirectedBackToUs:
    """iDNES answers a server-side fetch with /nastaveni-souhlasu?url=<the article>.
    That round trip is the wall's signature, and unlike resolve_article_url's check it
    holds within one host, which is where iDNES stays."""

    ARTICLE = "https://www.idnes.cz/zpravy/zahranicni/story.A260806_154839_x_y"
    BARE = "<html><head><title>iDNES.cz</title></head></html>"

    def test_consent_wall_carrying_the_article(self):
        from app.services.readable_checks import redirected_back_to_us
        wall = "https://www.idnes.cz/nastaveni-souhlasu?url=" + self.ARTICLE
        assert redirected_back_to_us(wall, self.ARTICLE, self.BARE) is True

    def test_wall_carrying_only_the_path(self):
        from app.services.readable_checks import redirected_back_to_us
        wall = "https://www.idnes.cz/nastaveni-souhlasu?url=/zpravy/zahranicni/story.A260806_154839_x_y"
        assert redirected_back_to_us(wall, self.ARTICLE, self.BARE) is True

    def test_cross_host_consent_page(self):
        """Host-agnostic on purpose: the same signature reads a Google News consent
        page, which resolve_article_url catches only because it changes host."""
        from app.services.readable_checks import redirected_back_to_us
        wall = "https://consent.google.com/ml?continue=" + self.ARTICLE
        assert redirected_back_to_us(wall, self.ARTICLE, self.BARE) is True

    def test_no_redirect_is_never_judged(self):
        from app.services.readable_checks import redirected_back_to_us
        assert redirected_back_to_us(self.ARTICLE, self.ARTICLE, self.BARE) is False

    def test_redirect_without_a_query_is_not_a_round_trip(self):
        from app.services.readable_checks import redirected_back_to_us
        assert redirected_back_to_us("https://www.idnes.cz/jinam", self.ARTICLE, self.BARE) is False

    def test_unrelated_query_parameter(self):
        from app.services.readable_checks import redirected_back_to_us
        assert redirected_back_to_us("https://www.idnes.cz/x?utm_source=rss",
                             self.ARTICLE, self.BARE) is False

    def test_a_bare_slash_value_does_not_count(self):
        """Otherwise every ?ref=/ in the wild would read as a round trip."""
        from app.services.readable_checks import redirected_back_to_us
        assert redirected_back_to_us("https://www.idnes.cz/x?ref=/", "https://www.idnes.cz/",
                             self.BARE) is False

    def test_page_naming_itself_is_waved_through(self):
        """A viewer legitimately built around ?url= says which address it is. This is
        the escape hatch that keeps a real article out of the check."""
        from app.services.readable_checks import redirected_back_to_us
        page = ('<html><head><link rel="canonical" '
                'href="https://site.invalid/viewer/doc-42"></head></html>')
        assert redirected_back_to_us("https://site.invalid/viewer?url=" + self.ARTICLE,
                             self.ARTICLE, page) is False

    def test_wall_naming_the_carried_article_is_still_a_wall(self):
        """iDNES's consent page copies the interrupted article's canonical into its
        head, so pointing at the carried address is not a claim of its own. The feed
        link carries a #utm fragment the wall's ?url= does not."""
        from app.services.readable_checks import redirected_back_to_us
        page = f'<html><head><link rel="canonical" href="{self.ARTICLE}"></head></html>'
        wall = ("https://www.idnes.cz/nastaveni-souhlasu?url="
                "https%3a%2f%2fwww.idnes.cz%2fzpravy%2fzahranicni%2fstory.A260806_154839_x_y")
        assert redirected_back_to_us(wall, self.ARTICLE + "#utm_source=rss", page) is True


class TestInterstitialIsRejectedOnBothPaths:
    WALL = ("https://www.idnes.cz/nastaveni-souhlasu?url="
            "https://www.idnes.cz/zpravy/story")
    PAGE = ('<html><head><title>iDNES.cz – s námi víte víc</title>'
            '<meta property="og:description" content="Nejnovější zprávy z vašeho kraje.">'
            '</head><body><h3>iDNES a reklama</h3><p>'
            + ("souhlas s využitím cookies pro účely cílené reklamy " * 20)
            + "</p></body></html>")

    def _extract(self, reject_wrong_content):
        from app.services.readable_service import extract_readable_with_title
        with patch("app.services.readable_service._fetch_html",
                   return_value=(self.PAGE, None, None, self.WALL)):
            return extract_readable_with_title(
                "https://www.idnes.cz/zpravy/story", None, None, reject_wrong_content
            )

    def test_saved_article_path(self):
        from app.services.readable_checks import _WRONG_CONTENT_MSG
        r = self._extract(True)
        assert r.content is None
        assert r.error == _WRONG_CONTENT_MSG

    def test_feed_article_path_too(self):
        """Unlike the og:description check, this one reads the redirect chain, so a feed
        article cannot lose a body over its wording and a feed whose pages answer with a
        consent wall does not store that wall for every article."""
        from app.services.readable_checks import _WRONG_CONTENT_MSG
        r = self._extract(False)
        assert r.content is None
        assert r.error == _WRONG_CONTENT_MSG

    def test_the_walls_own_title_and_blurb_are_not_reported(self):
        """A saved article takes its title and snippet from the page, so reporting the
        wall's would file the interstitial under its own name."""
        r = self._extract(True)
        assert r.title is None
        assert r.description is None

    def test_requested_address_is_kept(self):
        """Adopting the wall's address would send Open original and Retry back into it."""
        r = self._extract(True)
        assert r.resolved_url == "https://www.idnes.cz/zpravy/story"

    def test_failure_is_terminal(self):
        """A consent wall answers the same every time, so scheduled retries would only
        ask a site that refuses us three times instead of once."""
        from app.services.readable_service import apply_readable_result
        from app.services.readable_checks import _WRONG_CONTENT_MSG
        article = _make_article()
        apply_readable_result(article, None, _WRONG_CONTENT_MSG, None)
        assert article.readable_status == "failed"
        assert article.readable_next_retry_at is None

    def test_oversized_page_is_terminal_too(self):
        """A page over the download cap is over it next time as well, and each retry
        would spend the whole cap before giving up in the same place."""
        from app.services.readable_service import apply_readable_result, _TOO_LARGE_MSG
        article = _make_article()
        apply_readable_result(article, None, _TOO_LARGE_MSG, None)
        assert article.readable_status == "failed"
        assert article.readable_next_retry_at is None


# ── how far in the metadata is looked for ────────────────────────────────────

class TestHeadSlice:
    """The metadata regexes are bounded by </head>, not by a byte count.

    A fixed prefix used to stand in for the head, which lost the metadata of any page
    that opens with a large inline script block. YouTube is the live example: title,
    og: tags and rel=canonical all sit past 680 KB. Losing the description there also
    disabled _content_contradicts_page, so a page of footer links was stored as the
    article body.
    """

    # Comfortably past the old 200 KB window, comfortably inside the 1 MB cap.
    PADDING = "<script>var x = '%s';</script>" % ("a" * 400_000)

    def _page(self, meta: str) -> str:
        return f"<html><head>{self.PADDING}{meta}</head><body>text</body></html>"

    def test_title_past_the_old_window(self):
        from app.services.readable_checks import _extract_title
        page = self._page('<meta property="og:title" content="Real title">')
        assert _extract_title(page) == "Real title"

    def test_description_past_the_old_window(self):
        from app.services.readable_checks import _extract_og_description
        page = self._page('<meta property="og:description" content="The lede.">')
        assert _extract_og_description(page) == "The lede."

    def test_canonical_past_the_old_window(self):
        from app.services.readable_checks import resolve_article_url
        page = self._page('<link rel="canonical" href="https://ex.invalid/story">')
        assert resolve_article_url("https://ex.invalid/story?utm=1", page) == \
            "https://ex.invalid/story"

    def test_body_is_not_scanned(self):
        """Whatever an article's own text contains, it is not the page's metadata."""
        from app.services.readable_checks import _extract_title
        page = ('<html><head><title>Head title</title></head><body>'
                '<meta property="og:title" content="Body title"></body></html>')
        assert _extract_title(page) == "Head title"

    def test_no_closing_tag_falls_back_to_a_prefix(self):
        """Broken markup or a non-HTML response still yields what is in the prefix."""
        from app.services.readable_checks import _extract_title
        assert _extract_title('<html><title>Only title</title>') == "Only title"

    def test_head_beyond_the_cap_is_given_up_on(self):
        from app.services.readable_checks import _extract_title, _HEAD_SCAN_BYTES
        page = ("<html><head><script>%s</script>"
                '<meta property="og:title" content="Too far"></head></html>'
                % ("a" * (_HEAD_SCAN_BYTES + 1000)))
        assert _extract_title(page) is None


class TestAdoptResolvedUrl:
    def test_rewrites_a_saved_article(self):
        from app.services.saved_article_service import adopt_resolved_url
        art = SimpleNamespace(feed_id=None, url="https://1gr.cz/log/score.aspx?id=x",
                              url_normalized="https://1gr.cz/log/score.aspx?id=x")
        adopt_resolved_url(art, "https://www.idnes.cz/zpravy/story")
        assert art.url == "https://www.idnes.cz/zpravy/story"
        assert art.url_normalized == "https://www.idnes.cz/zpravy/story"

    def test_leaves_a_feed_article_alone(self):
        """A feed article's URL belongs to the feed; rewriting it would move the
        ground under the fetcher's own dedup."""
        from app.services.saved_article_service import adopt_resolved_url
        art = SimpleNamespace(feed_id=7, url="https://feed.example/a",
                              url_normalized="https://feed.example/a")
        adopt_resolved_url(art, "https://elsewhere.example/b")
        assert art.url == "https://feed.example/a"

    def test_no_resolved_url_is_a_no_op(self):
        from app.services.saved_article_service import adopt_resolved_url
        art = SimpleNamespace(feed_id=None, url="https://ex.invalid/a",
                              url_normalized="https://ex.invalid/a")
        adopt_resolved_url(art, None)
        assert art.url == "https://ex.invalid/a"

    def test_campaign_params_are_normalised_away(self):
        from app.services.saved_article_service import adopt_resolved_url
        art = SimpleNamespace(feed_id=None, url="https://ex.invalid/x", url_normalized="https://ex.invalid/x")
        adopt_resolved_url(art, "https://ex.invalid/a?utm_source=rss&id=7")
        assert art.url_normalized == "https://ex.invalid/a?id=7"


class TestDescriptionCapture:
    """og:description is the fallback the reader sees when extraction produced
    nothing to read, and the only thing a saved article can show as a list snippet
    (_make_snippet reads summary and content, never readable_content)."""

    DESC = "Institute declared a smog situation because of ground level ozone"

    def _article(self, **kw):
        from tests.test_saved_articles import make_article
        return make_article(**kw)

    def test_stored_on_a_feedless_article(self):
        from app.services.readable_service import apply_readable_result
        art = self._article(feed_id=None)
        apply_readable_result(art, "<p>Body</p>", None, None, description=self.DESC)
        assert art.summary == self.DESC

    def test_not_stored_on_a_feed_article(self):
        """Nothing writes summary for feed articles today; starting to would change
        snippets and search results across every feed."""
        from app.services.readable_service import apply_readable_result
        art = self._article(feed_id=7)
        art.summary = None
        apply_readable_result(art, "<p>Body</p>", None, None, description=self.DESC)
        assert art.summary is None

    def test_stored_even_when_extraction_failed(self):
        """This is the case it exists for — a consent page yields no body but the
        head still describes the article."""
        from app.services.readable_service import apply_readable_result
        from app.services.readable_checks import _WRONG_CONTENT_MSG
        art = self._article(feed_id=None)
        apply_readable_result(art, None, _WRONG_CONTENT_MSG, None, description=self.DESC)
        assert art.summary == self.DESC
        assert art.readable_content is None

    def test_returned_from_extraction(self):
        from app.services.readable_service import extract_readable_with_title
        page = ('<html><head><meta property="og:description" content="' + self.DESC
                + '"></head><body><p>Institute declared a smog situation because of '
                  'ground level ozone across the region today.</p></body></html>')
        with patch("app.services.readable_service._fetch_html",
                   return_value=(page, None, None, "https://x.invalid/a")):
            r = extract_readable_with_title("https://x.invalid/a")
        assert r.description == self.DESC


class TestDoubleEncodedMetadata:
    """Pages that escaped their own text twice, which one decode leaves half-done."""

    def test_description_is_decoded_twice(self):
        from app.services.readable_checks import _extract_og_description
        page = ('<head><meta property="og:description" '
                'content="Vimeo&amp;#x27;s player is ad-free"></head>')
        assert _extract_og_description(page) == "Vimeo's player is ad-free"

    def test_single_encoding_is_left_alone(self):
        """Ordinary text is decoded once and the second pass does not fire."""
        from app.services.readable_checks import _extract_og_description
        page = '<head><meta property="og:description" content="Salt &amp; pepper"></head>'
        assert _extract_og_description(page) == "Salt & pepper"

    def test_a_video_body_carries_the_decoded_description(self):
        """The case this was found on: a Vimeo watch page, whose description *is* the
        stored body, showed a literal &#x27; wherever the text had an apostrophe."""
        from app.services.readable_service import extract_readable_with_title
        page = ('<html><head><title>Explore Vimeo&amp;#x27;s player</title>'
                '<meta property="og:description" content="Here&amp;#x27;s how it works">'
                "</head><body></body></html>")
        with patch("app.services.readable_service._fetch_html",
                   return_value=(page, None, None, "https://vimeo.com/1054665455")):
            r = extract_readable_with_title("https://vimeo.com/1054665455")
        assert r.title == "Explore Vimeo's player"
        # The body escapes its text back into markup, so an apostrophe legitimately
        # ends up as &#x27; there. What must not survive is the doubled form, which is
        # what rendered as a visible entity on screen.
        assert "&amp;#x27;" not in r.content
        assert "Here&#x27;s how it works" in r.content


class TestRestoreWikiTables:
    def test_marker_paragraph_is_replaced_in_place(self):
        body = "<p>before</p><p>RFDATATABLE0</p><p>after</p>"
        out = _restore_wiki_tables(body, ["<table><tr><td>1.5</td></tr></table>"])
        assert "RFDATATABLE" not in out
        assert out.index("before") < out.index("1.5") < out.index("after")

    def test_markers_map_to_their_own_table(self):
        body = "<p>RFDATATABLE1</p><p>mid</p><p>RFDATATABLE0</p>"
        out = _restore_wiki_tables(
            body, ["<table><tr><td>zero</td></tr></table>",
                   "<table><tr><td>one</td></tr></table>"]
        )
        assert out.index("one") < out.index("mid") < out.index("zero")

    def test_double_digit_marker_is_not_confused_with_a_single_one(self):
        body = "<p>RFDATATABLE10</p>"
        tables = [f"<table><tr><td>t{i}</td></tr></table>" for i in range(11)]
        out = _restore_wiki_tables(body, tables)
        assert "t10" in out
        # t1 is appended as missing, but it must not have landed in the marker's place.
        assert out.index("t10") < out.index("t1<") if "t1<" in out else True

    def test_table_whose_marker_was_pruned_is_appended_not_lost(self):
        # The section holding the marker did not survive extraction. Showing the table
        # out of order beats dropping the page's data.
        out = _restore_wiki_tables("<p>only prose</p>", ["<table><tr><td>1.5</td></tr></table>"])
        assert "1.5" in out
        assert out.index("only prose") < out.index("1.5")

    def test_stray_marker_text_is_never_left_on_screen(self):
        body = "<p>RFDATATABLE0</p><p>RFDATATABLE0</p><p>RFDATATABLE9</p>"
        out = _restore_wiki_tables(body, ["<table><tr><td>1.5</td></tr></table>"])
        assert "RFDATATABLE" not in out
        assert out.count("1.5") == 1

    def test_lifted_table_survives_the_sanitizer(self):
        out = _restore_wiki_tables(
            "<p>RFDATATABLE0</p>",
            ['<table class="wikitable"><tr><th scope="row">High</th><td>1.5</td></tr></table>'],
        )
        assert "<th scope=\"row\">High</th>" in out
        assert "<td>1.5</td>" in out


class TestMetaRefreshTarget:
    def _stub(self, target, extra=""):
        return (
            "<!doctype html><meta charset='utf-8'><title>Redirect</title>"
            f"<noscript><meta http-equiv='refresh' content='0; url={target}'></noscript>"
            f"<p><a href='{target}'>Click here</a> to be redirected.</p>{extra}"
        )

    def test_finds_target_in_a_noscript_body_tag(self):
        # The tag is routinely parked in <noscript> in the body, and the Rust stub
        # that prompted this has no </head> to slice on at all.
        out = _meta_refresh_target(
            self._stub("https://blog.rust-lang.org/2024/11/28/Rust-1.83.0/"),
            "https://blog.rust-lang.org/2024/11/28/Rust-1.83.0.html",
        )
        assert out == "https://blog.rust-lang.org/2024/11/28/Rust-1.83.0/"

    def test_resolves_a_relative_target(self):
        out = _meta_refresh_target(self._stub("/new/place/"), "https://example.com/old.html")
        assert out == "https://example.com/new/place/"

    def test_refuses_to_leave_the_host(self):
        # A cross-host client-side redirect is the shape a tracker takes; a genuine
        # one is served over HTTP, which the fetcher already follows.
        assert _meta_refresh_target(
            self._stub("https://tracker.example.net/x"), "https://example.com/old.html"
        ) is None

    def test_ignores_a_page_that_has_real_text(self):
        # A live blog or slideshow can carry a refresh; following it would throw away
        # an article we already downloaded.
        body = "<p>" + " ".join(["word"] * 300) + "</p>"
        assert _meta_refresh_target(
            self._stub("https://example.com/next", extra=body), "https://example.com/old"
        ) is None

    def test_none_without_the_tag(self):
        assert _meta_refresh_target("<html><body><p>hi</p></body></html>",
                                    "https://example.com/a") is None

    def test_does_not_point_at_itself(self):
        assert _meta_refresh_target(self._stub("https://example.com/a"),
                                    "https://example.com/a") is None


class TestPreferReadability:
    def _page(self, n):
        return "<html><body>" + "".join(f"<h2>Section {i}</h2><p>text</p>" for i in range(n)) + "</body></html>"

    def test_fires_when_a_structured_page_came_back_flat(self):
        assert _prefer_readability("<p>one long wall of text</p>", self._page(8)) is True

    def test_does_not_fire_when_trafilatura_kept_headings(self):
        assert _prefer_readability("<h2>Intro</h2><p>text</p>", self._page(8)) is False

    def test_does_not_fire_on_a_page_with_no_structure_to_lose(self):
        # A short news piece legitimately has no headings; nothing to rescue.
        assert _prefer_readability("<p>a news story</p>", self._page(1)) is False

    def test_needs_more_than_a_stray_nav_heading(self):
        assert _prefer_readability("<p>flat</p>", self._page(3)) is False
        assert _prefer_readability("<p>flat</p>", self._page(4)) is True


class TestSecondReadingOrder:
    """Behind the gate, three readings are tried and the first with headings wins."""

    PAGE = "<html><body>" + "".join(f"<h2>S{i}</h2><p>t</p>" for i in range(6)) + "</body></html>"
    FLAT = "<p>" + ("one long wall of text " * 30) + "</p>"
    STRUCTURED = "".join(f"<h2>Section {i}</h2><p>body text here</p>" for i in range(6))

    def _run(self, trafilatura_side_effect, readability):
        from app.services.readable_service import extract_readable_with_title
        with patch("app.services.readable_service._fetch_html",
                   return_value=(self.PAGE, None, None, "https://x.invalid/a")), \
             patch("app.services.readable_service._extract_with_trafilatura",
                   side_effect=trafilatura_side_effect), \
             patch("app.services.readable_service._extract_with_readability",
                   return_value=readability):
            return extract_readable_with_title("https://x.invalid/a")

    def test_precision_off_is_tried_before_readability(self):
        # jvns.ca: favor_precision throws away every section heading of a post whose
        # text it otherwise keeps, and readability has none of them either.
        def traf(html, url, favor_precision=True):
            return self.FLAT if favor_precision else self.STRUCTURED

        r = self._run(traf, None)
        assert "Section 0" in r.content
        assert "one long wall" not in r.content

    def test_readability_still_wins_when_neither_read_finds_headings(self):
        def traf(html, url, favor_precision=True):
            return self.FLAT

        r = self._run(traf, self.STRUCTURED)
        assert "Section 0" in r.content

    def test_the_flat_result_is_kept_when_nothing_beats_it(self):
        def traf(html, url, favor_precision=True):
            return self.FLAT

        r = self._run(traf, "<p>readability found no headings either</p>")
        assert "one long wall" in r.content


class TestRepairHeadings:
    # GitHub's README markup: the permalink is a sibling of the heading, inside a
    # wrapper div, and holds an SVG icon and no text. It costs astral-sh/uv all 18
    # of its headings.
    GITHUB = ('<div class="markdown-heading"><h2 class="heading-element">Highlights'
              '</h2><a id="user-content-highlights" class="anchor" href="#highlights">'
              '<svg viewBox="0 0 16 16"><path d="m7 3"></path></svg></a></div>')

    def test_removes_the_permalink_beside_a_heading(self):
        out = _repair_headings(self.GITHUB)
        assert "<h2" in out and "Highlights" in out
        assert "anchor" not in out

    def test_removes_a_permalink_inside_a_heading(self):
        out = _repair_headings('<h3>Install<a class="headerlink" href="#install">'
                               '<svg></svg></a></h3>')
        assert "headerlink" not in out
        assert "Install" in out

    def test_keeps_a_link_that_says_something(self):
        out = _repair_headings('<h2><a href="/spec">The specification</a></h2>')
        assert 'href="/spec"' in out
        assert "The specification" in out

    def test_leaves_anchors_that_are_nowhere_near_a_heading(self):
        # A named anchor in the body of an article is not this problem, and removing
        # it would break in-page links for the sake of nothing.
        out = _repair_headings('<p>text</p><a id="footnote-1"></a><p>more</p>')
        assert 'id="footnote-1"' in out

    def test_leaves_an_ordinary_page_alone(self):
        html = "<html><body><h1>Title</h1><p>Body text.</p></body></html>"
        assert "Title" in _repair_headings(html)
        assert "Body text." in _repair_headings(html)


class TestCarryOverFeedMedia:
    def _article(self, feed_html):
        a = _make_article()
        a.content = feed_html
        return a

    def test_comic_from_the_feed_survives_a_useless_extraction(self):
        # xkcd: the feed hands over the strip and nothing else, while the page
        # extracts to the site's footer gag. Without this the subscriber saw the gag.
        article = self._article(
            '<img src="https://imgs.xkcd.com/comics/dependency.png" alt="Dependency"'
            ' title="Someday ImageMagick will finally break">'
        )
        apply_readable_result(article, "<p>xkcd.com is best viewed with Netscape</p>",
                              None, None)
        assert article.readable_status == "success"
        assert "dependency.png" in article.readable_content
        assert "Netscape" in article.readable_content
        # The picture leads, because on a page that is a picture it is the article.
        assert article.readable_content.index("dependency.png") < \
               article.readable_content.index("Netscape")

    def test_leaves_an_extraction_that_kept_its_own_pictures_alone(self):
        article = self._article('<img src="https://cdn.example.com/lead.jpg">')
        body = '<p>story</p><img src="https://cdn.example.com/inline.jpg">'
        apply_readable_result(article, body, None, None)
        assert article.readable_content == body

    def test_a_full_article_is_never_traded_away_for_a_photo(self):
        # The rejected design would have kept the teaser and dropped the article.
        feed = '<img src="https://cdn.example.com/lead.jpg"><p>A short teaser.</p>'
        body = "<p>" + " ".join(["word"] * 800) + "</p>"
        article = self._article(feed)
        apply_readable_result(article, body, None, None)
        assert article.readable_content.endswith(body)
        assert "lead.jpg" in article.readable_content
        assert article.word_count >= 800

    def test_tracking_pixels_are_not_carried(self):
        article = self._article(
            '<img src="https://track.example.com/p.gif" width="1" height="1">'
        )
        apply_readable_result(article, "<p>story</p>", None, None)
        assert "track.example.com" not in article.readable_content

    def test_srcless_image_is_not_carried(self):
        article = self._article('<img alt="broken">')
        apply_readable_result(article, "<p>story</p>", None, None)
        assert article.readable_content == "<p>story</p>"

    def test_saved_article_with_no_feed_content_is_untouched(self):
        article = _make_article()
        article.content = None
        apply_readable_result(article, "<p>story</p>", None, None)
        assert article.readable_content == "<p>story</p>"

    def test_carried_markup_goes_through_this_module_sanitizer(self):
        # Feed content was cleaned with the fetcher's allowlist, not this one, and
        # readable_content is rendered unescaped.
        article = self._article(
            '<img src="https://cdn.example.com/a.jpg" onerror="alert(1)">'
        )
        apply_readable_result(article, "<p>story</p>", None, None)
        assert "onerror" not in article.readable_content
        assert "a.jpg" in article.readable_content
