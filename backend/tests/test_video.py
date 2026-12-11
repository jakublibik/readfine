"""Unit tests for app.utils.video: recognising a video URL and building its markup.

Pure functions, no DB and no HTTP. The extraction path that *uses* them lives in
test_service_readable.py (TestExtractReadableVideoPage).
"""
import re

import pytest

from app.utils.video import (
    description_paragraphs,
    drop_duplicate_video_thumbs,
    link_chapter_marks,
    linked_thumbs_to_video_figures,
    rewrite_thumb_srcs,
    thumb_proxy_path,
    tidy_feed_videos,
    video_body_from_feed,
    video_figure,
    video_target,
    youtube_full_description,
)


class TestVideoTarget:
    @pytest.mark.parametrize("url,expected", [
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", ("youtube", "dQw4w9WgXcQ")),
        ("https://youtube.com/watch?v=dQw4w9WgXcQ&t=30s", ("youtube", "dQw4w9WgXcQ")),
        ("https://m.youtube.com/watch?v=dQw4w9WgXcQ", ("youtube", "dQw4w9WgXcQ")),
        ("https://youtu.be/dQw4w9WgXcQ", ("youtube", "dQw4w9WgXcQ")),
        ("https://youtu.be/dQw4w9WgXcQ?t=30", ("youtube", "dQw4w9WgXcQ")),
        ("https://www.youtube.com/shorts/abc123XYZ_-", ("youtube", "abc123XYZ_-")),
        ("https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ", ("youtube", "dQw4w9WgXcQ")),
        ("https://vimeo.com/76979871", ("vimeo", "76979871")),
        ("https://player.vimeo.com/video/76979871", ("vimeo", "76979871")),
    ])
    def test_recognises_video_pages(self, url, expected):
        assert video_target(url) == expected

    @pytest.mark.parametrize("url", [
        # Pages on the same hosts that are not a single video: replacing one of these
        # with a thumbnail would throw away the page the user actually asked for.
        "https://www.youtube.com/@LinusTechTips",
        "https://www.youtube.com/playlist?list=PL1234567890",
        "https://www.youtube.com/feeds/videos.xml?channel_id=UC123",
        "https://vimeo.com/channels/staffpicks",
        # Right shape, wrong host.
        "https://example.com/watch?v=dQw4w9WgXcQ",
        # An id that could not be one, so nothing is built from it.
        "https://www.youtube.com/watch?v=../../evil",
        "https://youtu.be/",
        None,
    ])
    def test_ignores_everything_else(self, url):
        assert video_target(url) is None


class TestVideoFigure:
    """The stored markup points its thumbnail at our proxy, never at the video host."""

    def test_youtube_thumbnail_is_the_proxy_path(self):
        fig = video_figure("youtube", "dQw4w9WgXcQ")
        assert '<img src="/img/video-thumb/youtube/dQw4w9WgXcQ"' in fig
        assert "img.youtube.com" not in fig
        # The link still goes out to the video on its own site.
        assert 'href="https://www.youtube.com/watch?v=dQw4w9WgXcQ"' in fig
        # The ids the player rebuilds from survive.
        assert 'data-video-provider="youtube"' in fig
        assert 'data-video-id="dQw4w9WgXcQ"' in fig

    def test_vimeo_thumbnail_is_the_proxy_path_not_vumbnail(self):
        fig = video_figure("vimeo", "76979871")
        assert '<img src="/img/video-thumb/vimeo/76979871"' in fig
        assert "vumbnail.com" not in fig
        assert 'href="https://vimeo.com/76979871"' in fig

    def test_proxy_path_shape(self):
        assert thumb_proxy_path("youtube", "abc123") == "/img/video-thumb/youtube/abc123"


class TestRewriteThumbSrcs:
    """Bodies stored before the proxy carry absolute thumbnail addresses; rendering
    redirects those to the proxy so an old article leaks no less than a new one."""

    def test_rewrites_legacy_youtube_thumb(self):
        html = '<figure><img src="https://img.youtube.com/vi/dQw4w9WgXcQ/hqdefault.jpg"></figure>'
        assert rewrite_thumb_srcs(html) == (
            '<figure><img src="/img/video-thumb/youtube/dQw4w9WgXcQ"></figure>'
        )

    def test_rewrites_legacy_vumbnail_thumb(self):
        html = '<img src="https://vumbnail.com/76979871.jpg" alt="Video thumbnail">'
        assert rewrite_thumb_srcs(html) == (
            '<img src="/img/video-thumb/vimeo/76979871" alt="Video thumbnail">'
        )

    def test_leaves_ordinary_images_alone(self):
        html = '<img src="https://cdn.example.com/photo.jpg">'
        assert rewrite_thumb_srcs(html) == html

    def test_leaves_already_proxied_content_alone(self):
        html = '<img src="/img/video-thumb/youtube/dQw4w9WgXcQ">'
        assert rewrite_thumb_srcs(html) == html

    def test_does_not_match_a_bad_id(self):
        # The path where the id should be is not a valid id, so it is left untouched
        # rather than proxied to something that would 404 anyway.
        html = '<img src="https://vumbnail.com/not-a-number.jpg">'
        assert rewrite_thumb_srcs(html) == html

    @pytest.mark.parametrize("value", [None, ""])
    def test_passes_empty_through(self, value):
        assert rewrite_thumb_srcs(value) == value


class TestDropDuplicateVideoThumbs:
    """A feed that repeats a video's thumbnail as its own upload shows it once."""

    # Bitcoin Magazine's video item as stored after nh3.
    BM = (
        '<div><a href="https://www.youtube.com/watch?v=BnPj356IW9c">'
        '<img alt="Watch video" src="https://img.youtube.com/vi/BnPj356IW9c/hqdefault.jpg">'
        '<span>▶</span></a></div><hr>'
        '<p><a href="https://bitcoinmagazine.com">Bitcoin Magazine</a><br>\n'
        '<img src="https://bitcoinmagazine.com/wp-content/uploads/2026/12/quantum-fix-BnPj356IW9c.jpg"><br>\n'
        '<a href="https://bitcoinmagazine.com/videos/quantum-fix">Quantum Fix</a></p>'
        '<p>Text<br>\n<img alt="x" src="https://s.w.org/images/core/emoji/1f449.png"> link</p>'
    )

    def test_drops_the_repeated_upload_and_the_loose_play_glyph(self):
        out = drop_duplicate_video_thumbs(self.BM)
        assert "wp-content" not in out
        assert "▶" not in out
        assert out.count("<img") == 2  # the YouTube thumbnail and the emoji
        assert "img.youtube.com/vi/BnPj356IW9c" in out
        assert "Bitcoin Magazine</a><br>\n<a href" in out

    def test_keeps_a_different_video_and_ordinary_images(self):
        html = (
            '<img src="https://img.youtube.com/vi/BnPj356IW9c/hqdefault.jpg">'
            '<img src="https://example.com/other-dQw4w9WgXcQ.jpg">'
            '<img src="https://example.com/xBnPj356IW9c.jpg">'
        )
        assert drop_duplicate_video_thumbs(html) == html

    def test_an_upload_before_the_thumbnail_is_kept(self):
        # Only a later copy counts as the repeat.
        html = (
            '<img src="https://example.com/BnPj356IW9c.jpg">'
            '<img src="https://img.youtube.com/vi/BnPj356IW9c/hqdefault.jpg">'
        )
        assert drop_duplicate_video_thumbs(html) == html

    def test_a_play_glyph_with_text_is_kept(self):
        html = '<img src="a.jpg"><span>▶ Play the episode</span>'
        assert drop_duplicate_video_thumbs(html) == html

    @pytest.mark.parametrize("value", [None, ""])
    def test_passes_empty_through(self, value):
        assert drop_duplicate_video_thumbs(value) == value


class TestLinkedThumbsToVideoFigures:
    """A feed's hand-made "thumbnail linking to YouTube" becomes our video figure."""

    def test_converts_a_linked_thumbnail(self):
        html = (
            '<div><a href="https://www.youtube.com/watch?v=BnPj356IW9c" rel="noopener noreferrer">'
            '<img alt="Watch video" src="https://img.youtube.com/vi/BnPj356IW9c/hqdefault.jpg"></a></div>'
        )
        assert linked_thumbs_to_video_figures(html) == (
            f'<div>{video_figure("youtube", "BnPj356IW9c")}</div>'
        )

    def test_reads_an_escaped_href(self):
        html = (
            '<a href="https://www.youtube.com/watch?v=BnPj356IW9c&amp;t=30s">'
            '<img src="https://i.ytimg.com/vi/BnPj356IW9c/maxresdefault.jpg"></a>'
        )
        assert linked_thumbs_to_video_figures(html) == video_figure("youtube", "BnPj356IW9c")

    @pytest.mark.parametrize("html", [
        # The image is some other video's thumbnail.
        '<a href="https://www.youtube.com/watch?v=BnPj356IW9c">'
        '<img src="https://img.youtube.com/vi/dQw4w9WgXcQ/hqdefault.jpg"></a>',
        # An ordinary picture linking to YouTube.
        '<a href="https://www.youtube.com/watch?v=BnPj356IW9c">'
        '<img src="https://example.com/banner.jpg"></a>',
        # A channel, not a video.
        '<a href="https://www.youtube.com/@SomeChannel">'
        '<img src="https://img.youtube.com/vi/BnPj356IW9c/hqdefault.jpg"></a>',
        # The link holds text besides the image.
        '<a href="https://www.youtube.com/watch?v=BnPj356IW9c">'
        '<img src="https://img.youtube.com/vi/BnPj356IW9c/hqdefault.jpg"> Watch</a>',
    ])
    def test_leaves_anything_else_alone(self, html):
        assert linked_thumbs_to_video_figures(html) == html

    def test_tidy_links_chapters_of_the_video_above(self):
        html = (
            '<a href="https://www.youtube.com/watch?v=BnPj356IW9c">'
            '<img src="https://img.youtube.com/vi/BnPj356IW9c/hqdefault.jpg"></a>'
            '<p>Chapters:<br>'
            '<a href="https://www.youtube.com/watch?v=BnPj356IW9c&amp;t=0s" rel="noopener noreferrer">0:00</a> Intro<br>'
            '<a href="https://www.youtube.com/watch?v=BnPj356IW9c&amp;t=1m30s">1:30</a> Next<br>'
            '<a href="https://www.youtube.com/watch?v=dQw4w9WgXcQ&amp;t=10s">other video</a><br>'
            '<a href="https://www.youtube.com/watch?v=BnPj356IW9c">no time</a></p>'
        )
        out = tidy_feed_videos(html)
        assert ('<a href="https://www.youtube.com/watch?v=BnPj356IW9c&amp;t=0s" '
                'rel="noopener noreferrer" data-seek="0">0:00</a>') in out
        assert 't=1m30s" data-seek="90">' in out
        assert 't=10s">other video' in out
        assert 'BnPj356IW9c">no time' in out

    def test_tidy_is_idempotent(self):
        once = tidy_feed_videos(TestDropDuplicateVideoThumbs.BM)
        assert tidy_feed_videos(once) == once

    def test_chapters_without_a_video_above_are_left_alone(self):
        html = '<a href="https://www.youtube.com/watch?v=BnPj356IW9c&amp;t=59s">0:59</a>'
        assert link_chapter_marks(html) == html

    def test_tidy_handles_the_bitcoin_magazine_item(self):
        out = tidy_feed_videos(TestDropDuplicateVideoThumbs.BM)
        assert out.startswith(f'<div>{video_figure("youtube", "BnPj356IW9c")}</div><hr>')
        assert "wp-content" not in out
        assert "img.youtube.com" not in out


class TestYoutubeFullDescription:
    def test_reads_the_untruncated_description(self):
        html = '{"videoDetails":{"shortDescription":"First line.\\nSecond line.","lengthSeconds":"212"}}'
        assert youtube_full_description(html) == "First line.\nSecond line."

    def test_unescapes_json_escapes(self):
        html = r'{"shortDescription":"Quote \" and backslash \\ and é"}'
        assert youtube_full_description(html) == 'Quote " and backslash \\ and é'

    def test_absent_payload_returns_none(self):
        assert youtube_full_description("<html><body>no payload</body></html>") is None

    def test_broken_payload_returns_none(self):
        # Malformed escape: the fallback to og:description must be silent, never a raise.
        assert youtube_full_description(r'{"shortDescription":"bad \q escape"}') is None

    def test_empty_description_returns_none(self):
        assert youtube_full_description('{"shortDescription":"   "}') is None


class TestDescriptionParagraphs:
    def test_blank_lines_split_paragraphs(self):
        assert description_paragraphs("One.\n\nTwo.") == "<p>One.</p><p>Two.</p>"

    def test_single_newlines_become_breaks(self):
        assert description_paragraphs("One.\nTwo.") == "<p>One.<br>Two.</p>"

    def test_markup_in_the_description_is_text(self):
        out = description_paragraphs('<script>alert(1)</script>')
        assert "<script>" not in out
        assert "&lt;script&gt;" in out

    def test_urls_are_left_as_text(self):
        assert description_paragraphs("See https://example.com/x") == "<p>See https://example.com/x</p>"

    def test_no_description_is_no_markup(self):
        assert description_paragraphs(None) == ""
        assert description_paragraphs("   ") == ""

    def test_timestamps_are_not_linked_without_a_video(self):
        assert description_paragraphs("0:00 Intro") == "<p>0:00 Intro</p>"


class TestTimestampLinks:
    _V = ("youtube", "dQw4w9WgXcQ")

    def _links(self, line):
        return re.findall(r'data-seek="(\d+)">([^<]+)</a>', description_paragraphs(line, self._V))

    def test_chapter_mark_becomes_a_seek(self):
        assert self._links("1:23 The setup") == [("83", "1:23")]

    def test_hours_are_counted(self):
        assert self._links("1:02:03 Long bit") == [("3723", "1:02:03")]

    def test_zero_mark_is_linked_too(self):
        # 0:00 opens the chapter list of nearly every description; a falsy second count
        # must still produce a link.
        assert self._links("0:00 Intro") == [("0", "0:00")]

    def test_several_marks_on_one_line(self):
        assert self._links("see 0:30 and 2:00") == [("30", "0:30"), ("120", "2:00")]

    @pytest.mark.parametrize("text", [
        "shot in 16:9 not 4:3",     # aspect ratios: no two-digit seconds field
        "a 1:1 call",
        "part 1:2 of the series",
        "at 1:2:3 nothing",         # not zero-padded, so not a timestamp
    ])
    def test_leaves_other_colon_numbers_alone(self, text):
        assert self._links(text) == []

    def test_href_points_at_the_same_moment_on_the_site(self):
        # The href is what a reader without the script gets, so it has to carry the
        # timestamp as well.
        out = description_paragraphs("1:23 The setup", self._V)
        assert 'href="https://www.youtube.com/watch?v=dQw4w9WgXcQ&amp;t=83s"' in out

    def test_vimeo_marks_point_at_vimeo(self):
        out = description_paragraphs("1:23 The setup", ("vimeo", "76979871"))
        assert 'href="https://vimeo.com/76979871#t=83s"' in out

    def test_text_around_a_mark_is_still_escaped(self):
        out = description_paragraphs("1:23 <b>bold</b>", self._V)
        assert "<b>" not in out
        assert "&lt;b&gt;" in out


class TestVideoBodyFromFeed:
    _DESC = "0:00 Intro\n\nSecond paragraph & a <tag>."

    def test_youtube_item_becomes_video_plus_description(self):
        body = video_body_from_feed(
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ", description_text=self._DESC)
        assert 'data-video-id="dQw4w9WgXcQ"' in body
        assert "Second paragraph &amp; a &lt;tag&gt;." in body
        assert 'data-seek="0"' in body

    def test_feed_html_is_ignored_when_text_is_given(self):
        body = video_body_from_feed(
            "https://youtu.be/dQw4w9WgXcQ", description_text="Just this",
            feed_html="<p>not this</p>")
        assert "Just this" in body
        assert "not this" not in body

    def test_other_feeds_keep_their_own_markup(self):
        # A feed that merely links a video writes real HTML in its items; escaping it
        # would put its tags on the screen, so the video goes above it untouched.
        body = video_body_from_feed(
            "https://youtu.be/dQw4w9WgXcQ", feed_html='<p>Post <a href="/x">link</a></p>')
        assert body.startswith("<figure")
        assert '<a href="/x">link</a>' in body

    def test_ordinary_article_is_not_a_video(self):
        assert video_body_from_feed("https://example.com/post", feed_html="<p>x</p>") is None

    def test_no_url_is_not_a_video(self):
        assert video_body_from_feed(None) is None

    def test_video_with_no_description_is_still_a_video(self):
        body = video_body_from_feed("https://youtu.be/dQw4w9WgXcQ", description_text="")
        assert 'data-video-id="dQw4w9WgXcQ"' in body


