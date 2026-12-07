"""GitHub 仓库链接识别与规范化，以及 HN HTML → 纯文本。

规则（基线 §3.2）：
- 只接受主机精确为 github.com 的 HTTP(S) 仓库链接
- 处理尾斜杠、.git 后缀、查询串、片段和大小写
- 跳过 issue、PR、blob、tree 等深层链接及 GitHub 功能路径
- requested_key 统一为小写 owner/repo，原链接保留
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlparse

from bs4 import BeautifulSoup

GITHUB_HOST = "github.com"

# GitHub 功能路径的第一段。命中即不是仓库 owner。
RESERVED_FIRST_SEGMENTS = frozenset(
    {
        "about",
        "account",
        "advisories",
        "apps",
        "campus",
        "codespaces",
        "collections",
        "contact",
        "customer-stories",
        "developers",
        "education",
        "enterprise",
        "enterprises",
        "events",
        "explore",
        "features",
        "features_footer",
        "gist",
        "github-copilot",
        "join",
        "login",
        "logout",
        "marketplace",
        "mobile",
        "new",
        "news",
        "notifications",
        "oauth",
        "orgs",
        "pricing",
        "pulls",
        "readme",
        "search",
        "security",
        "sessions",
        "settings",
        "site",
        "sponsors",
        "topics",
        "trending",
        "watching",
    }
)

# 仓库页下的功能子路径（出现即视为深层链接）
DEEP_SEGMENTS = frozenset(
    {
        "issues",
        "pull",
        "pulls",
        "blob",
        "tree",
        "commits",
        "commit",
        "releases",
        "actions",
        "projects",
        "milestones",
        "labels",
        "wiki",
        "discussions",
        "stargazers",
        "forks",
        "network",
        "graphs",
        "pulse",
        "compare",
        "deployments",
        "packages",
        "security",
        "branches",
        "tags",
        "archive",
        "raw",
        "blame",
        "watchers",
        "contribute",
    }
)


@dataclass(frozen=True)
class RepoLink:
    original_url: str
    requested_key: str  # 小写 owner/repo
    source: str  # "url" | "text"


def normalize_github_url(raw: str | None) -> str | None:
    """规范化为小写 owner/repo；不符合规则返回 None。"""
    if not raw:
        return None
    text_in = raw.strip()
    if text_in.startswith("//"):
        text_in = "https:" + text_in
    try:
        parts = urlparse(text_in)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https"):
        return None
    if parts.netloc.lower() != GITHUB_HOST:
        return None
    segments = [s for s in parts.path.split("/") if s]
    if len(segments) != 2:
        return None
    owner, repo = segments
    if owner.lower() in RESERVED_FIRST_SEGMENTS:
        return None
    if repo.lower() in DEEP_SEGMENTS:
        # 例如 github.com/owner/pulls 形式的伪路径
        return None
    if repo.lower().endswith(".git"):
        repo = repo[: -len(".git")]
    if not owner or not repo:
        return None
    if any(ch.isspace() for ch in owner + repo):
        return None
    return f"{owner}/{repo}".lower()


def extract_repo_links(
    url: str | None, text_html: str | None
) -> list[RepoLink]:
    """从故事外链和 text 的 <a href> 提取仓库链接，按 requested_key 去重。"""
    found: dict[str, RepoLink] = {}

    key = normalize_github_url(url)
    if key:
        found[key] = RepoLink(original_url=url.strip(), requested_key=key, source="url")

    if text_html:
        soup = BeautifulSoup(text_html, "html.parser")
        for anchor in soup.find_all("a"):
            href = anchor.get("href")
            key = normalize_github_url(href)
            if key and key not in found:
                found[key] = RepoLink(
                    original_url=href.strip(), requested_key=key, source="text"
                )
    return list(found.values())


def html_to_text(raw_html: str | None) -> str | None:
    """HN text 字段 HTML → 单行纯文本；空内容返回 None。"""
    if not raw_html:
        return None
    soup = BeautifulSoup(raw_html, "html.parser")
    for tag in soup(["script", "style"]):
        tag.decompose()
    collapsed = " ".join(soup.get_text(separator=" ").split())
    return collapsed or None


def clean_title(raw: str | None) -> str | None:
    """标题去首尾空白与不可见字符。"""
    if raw is None:
        return None
    collapsed = " ".join(str(raw).split())
    return collapsed or None
