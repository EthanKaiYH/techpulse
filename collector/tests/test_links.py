"""GitHub 链接提取与规范化、HTML → 纯文本的测试。"""

from __future__ import annotations

import pytest

from techpulse_collector.links import (
    clean_title,
    extract_repo_links,
    html_to_text,
    normalize_github_url,
)


class TestNormalize:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("https://github.com/foo/bar", "foo/bar"),
            ("https://github.com/foo/bar/", "foo/bar"),
            ("https://github.com/foo/bar.git", "foo/bar"),
            ("https://github.com/foo/bar?tab=readme", "foo/bar"),
            ("https://github.com/foo/bar#readme", "foo/bar"),
            ("https://GitHub.com/Foo/Bar", "foo/bar"),
            ("http://github.com/foo/bar", "foo/bar"),
            ("https://github.com/foo/bar.repo.js.bak", "foo/bar.repo.js.bak"),
            ("//github.com/foo/bar", "foo/bar"),
            ("https://github.com/0owner/repo.name", "0owner/repo.name"),
        ],
    )
    def test_accepted(self, raw, expected):
        assert normalize_github_url(raw) == expected

    @pytest.mark.parametrize(
        "raw",
        [
            "",
            None,
            "https://www.github.com/foo/bar",  # 主机必须精确为 github.com
            "https://gist.github.com/foo/abc",
            "https://raw.githubusercontent.com/foo/bar/main/x.py",
            "https://github.com/foo/bar/issues/12",
            "https://github.com/foo/bar/pull/3",
            "https://github.com/foo/bar/pulls",
            "https://github.com/foo/bar/blob/main/x.py",
            "https://github.com/foo/bar/tree/main",
            "https://github.com/foo/bar/releases/tag/v1",
            "https://github.com/foo/bar/commits",
            "https://github.com/foo",  # 只有 owner
            "https://github.com/",  # 根路径
            "https://github.com/orgs/github",  # 功能路径
            "https://github.com/topics/rust",
            "https://github.com/new",
            "https://github.com/marketplace",
            "https://gitlab.com/foo/bar",
            "ftp://github.com/foo/bar",
            "owner/repo",  # 无 scheme
            "https://github.com/foo/bar.git/issues",  # 深层
        ],
    )
    def test_rejected(self, raw):
        assert normalize_github_url(raw) is None


class TestExtract:
    def test_url_field(self):
        links = extract_repo_links("https://github.com/foo/bar", None)
        assert len(links) == 1
        assert links[0].requested_key == "foo/bar"
        assert links[0].source == "url"
        assert links[0].original_url == "https://github.com/foo/bar"

    def test_text_anchors(self):
        html = (
            '<p>see <a href="https://github.com/alpha/one">one</a> and '
            '<a href="https://github.com/beta/two.git">two</a>; '
            '<a href="https://github.com/alpha/one/issues/9">issue</a> skipped</p>'
        )
        links = extract_repo_links(None, html)
        keys = sorted(l.requested_key for l in links)
        assert keys == ["alpha/one", "beta/two"]
        assert all(l.source == "text" for l in links)
        assert links[0].original_url.endswith("alpha/one")

    def test_url_and_text_dedupe_same_key(self):
        html = '<a href="https://github.com/foo/bar/">repo</a>'
        links = extract_repo_links("https://github.com/foo/bar", html)
        assert len(links) == 1
        assert links[0].source == "url"

    def test_non_github_anchors_ignored(self):
        html = (
            '<a href="https://gitlab.com/a/b">gl</a> '
            '<a href="https://example.com/github.com/x/y">tricky</a> '
            '<a href="/relative/path">rel</a>'
        )
        assert extract_repo_links(None, html) == []

    def test_malformed_html_no_crash(self):
        html = "<a href='https://github.com/x/y'><b>unclosed"
        links = extract_repo_links(None, html)
        assert [l.requested_key for l in links] == ["x/y"]


class TestHtmlToText:
    def test_strips_script_style_and_tags(self):
        html = (
            "<p>Hello <b>world</b></p><script>alert(1)</script>"
            "<style>.x{}</style><p>second</p>"
        )
        text = html_to_text(html)
        assert text == "Hello world second"
        assert "alert" not in text
        assert ".x" not in text

    def test_whitespace_collapsed(self):
        assert html_to_text("<p>a</p>\n<p>  b   c </p>") == "a b c"

    def test_empty(self):
        assert html_to_text(None) is None
        assert html_to_text("") is None
        assert html_to_text("<script>x</script>") is None


class TestCleanTitle:
    def test_collapses_whitespace(self):
        assert clean_title("  A\t title \u00a0 B ") == "A title B"

    def test_none_and_empty(self):
        assert clean_title(None) is None
        assert clean_title("") is None
