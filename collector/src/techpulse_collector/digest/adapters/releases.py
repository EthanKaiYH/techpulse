from datetime import datetime
import re
from urllib.parse import urlencode
from bs4 import BeautifulSoup

from ..events import Candidate, SHANGHAI, public_url
from .common import timestamp

ANTIGRAVITY_CHANGELOG = "https://antigravity.google/docs/changelog/"
REPOS = {
    "openai/codex": "openai",
    "anthropics/claude-code": "anthropic",
    "openai/openai-agents-python": "openai",
    "vercel/ai": "vercel",
    "ollama/ollama": "ollama",
    "microsoft/vscode": "microsoft",
    "langchain-ai/langchain": "langchain",
}


def antigravity(ctx) -> list[Candidate]:
    page = BeautifulSoup(ctx.get(ANTIGRAVITY_CHANGELOG).content, "html.parser")
    panels = page.select(".rn-panel[data-panel-id]")
    if not any(panel.select_one("article.release-entry") for panel in panels):
        raise ValueError("Antigravity 更新日志结构变化")
    output = []
    for panel in panels:
        heading = panel.select_one(".rn-panel-heading")
        if not heading:
            continue
        for entry in panel.select("article.release-entry"):
            version = entry.find("h3")
            card = entry.select_one(".rn-card")
            day = entry.find("time")
            if not (version and card and day and entry.get("id")):
                continue
            tag = version.get_text(strip=True)
            if not re.fullmatch(r"v?\d+(?:\.\d+){2,3}", tag):
                continue
            release_time = entry.get("data-release-time", "")
            if release_time.isdecimal():
                stamp = timestamp(int(release_time) // 1000)
            else:
                try:
                    release_date = datetime.strptime(day.get_text(" ", strip=True), "%B %d, %Y")
                except ValueError:
                    continue
                stamp = int(release_date.replace(tzinfo=SHANGHAI).timestamp())
            if ctx.in_range(stamp):
                query = urlencode({"tab": panel["data-panel-id"], "version": tag.lstrip("v")})
                url = f"{ANTIGRAVITY_CHANGELOG}?{query}#{entry['id']}"
                output.append(Candidate("official:antigravity", url,
                                        f"{heading.get_text(strip=True)} · {tag}",
                                        card.get_text(" ", strip=True), stamp,
                                        vendor="google", kind="tool_update"))
    return output


def github(ctx, repo, vendor):
    output = []
    headers = {"Accept": "application/vnd.github+json"}
    if ctx.settings.github_token:
        headers["Authorization"] = f"Bearer {ctx.settings.github_token}"
    for page in range(1, 4):
        if ctx.github_requests >= ctx.settings.digest_github_budget:
            ctx.skipped[repo] = "budget"
            break
        ctx.github_requests += 1
        response = ctx.get(
            "https://api.github.com/repos/" + repo + "/releases",
            headers=headers,
            params={"per_page": 12 if repo == "openai/codex" else 30, "page": page},
            follow_redirects=False,
        )
        rows = response.json()
        if not isinstance(rows, list):
            raise ValueError("无效 release 列表")
        for row in rows:
            stamp = timestamp(row.get("published_at"))
            url = public_url(row.get("html_url") or "")
            tag = row.get("tag_name") or ""
            title = row.get("name") or tag
            if row.get("draft") or row.get("prerelease") or not ctx.in_range(stamp) or not url or not title:
                continue
            if repo == "openai/codex" and not re.fullmatch(r"(?:rust-)?v?\d+(?:\.\d+){2}", tag):
                continue
            project = "Codex CLI" if repo == "openai/codex" else repo.split("/")[-1]
            output.append(Candidate("github:" + repo, url, f"{project} · {title}",
                                    row.get("body") or "", stamp, vendor=vendor, kind="tool_update", raw=row))
        if not rows or "next" not in response.links:
            break
    return output
