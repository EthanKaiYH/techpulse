"""Read the verified RSS, JSON, GitHub REST and local HN sources."""

from datetime import datetime
from email.utils import parsedate_to_datetime
import hashlib
import logging
import re
import socket
import time
from urllib.parse import quote, urlencode, urljoin, urlsplit
from xml.etree import ElementTree as ET

from bs4 import BeautifulSoup
from httpx import ConnectError, HTTPStatusError, ReadError, RemoteProtocolError, Timeout, TimeoutException
from sqlalchemy import select

from ..models import HnStory
from .events import EXECUTION_MODEL_PUBLISHERS, MODEL_RELEASE_VENDORS, SHANGHAI, Candidate, public_url, relevant, text_only

logger = logging.getLogger(__name__)

RSS = (
    ("openai-news", "https://openai.com/news/rss.xml", "openai"),
    ("deepmind", "https://deepmind.google/blog/rss.xml", "google"),
    ("google-ai", "https://blog.google/innovation-and-ai/technology/ai/rss/", "google"),
    ("github-changelog", "https://github.blog/changelog/feed/", "github"),
    ("leiphone-ai", "https://www.leiphone.com/feed/categoryRss/name/ai", None),
    ("geekpark", "https://www.geekpark.net/rss", None),
    ("hnrss", "https://hnrss.org/newest?q=LLM+OR+GPT+OR+Claude&points=30", None),
)
HN_SEARCH = "https://hn.algolia.com/api/v1/search_by_date"
HN_KEYWORDS = ("LLM", "GPT", "Claude")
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
HF_ROOT = "https://hf-mirror.com"
HF_REQUEST_BUDGET = 10 + len(EXECUTION_MODEL_PUBLISHERS)


def timestamp(value) -> int | None:
    if type(value) is int:
        return value if 0 <= value <= 253402300799 else None
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        try:
            stamp = datetime.fromisoformat(value.strip())
        except ValueError:
            stamp = parsedate_to_datetime(value)
        return int(stamp.timestamp()) if stamp.tzinfo else None
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def parse_feed(content: bytes, source: str, base: str, vendor: str | None) -> list[Candidate]:
    root = ET.fromstring(content)
    if root.tag.rsplit("}", 1)[-1] not in {"rss", "feed", "RDF"}:
        raise ValueError("无效订阅源")
    nodes = root.findall(".//{*}item") + root.findall("./{*}entry")
    result = []
    for node in nodes:
        def field(*names: str) -> str:
            for name in names:
                child = node.find(f"{{*}}{name}")
                if child is not None:
                    return "".join(child.itertext())
            return ""

        title = text_only(field("title"))
        body = text_only(field("encoded", "content", "summary", "description"))
        links = [link for link in node.findall("{*}link") if link.get("rel") in (None, "alternate")]
        link = (links[0].get("href") or links[0].text or "").strip() if links else ""
        url = public_url(urljoin(base, link)) if link else None
        if not url or not title:
            continue
        kind = None
        if source == "github-changelog":
            if "copilot" not in (title + " " + body).casefold():
                continue
            kind = "tool_update"
        elif source in {"geekpark", "qbitai", "hnrss"} and not relevant(title + " " + body):
            continue
        published = field("pubDate", "published", "updated", "date")
        result.append(Candidate("rss:" + source, url, title, body, timestamp(published),
                                vendor=vendor, kind=kind, raw={"published": published, "title": title, "body": body}))
    return result


def local_stories(session, start: int, stop: int) -> list[Candidate]:
    rows = session.scalars(select(HnStory).where(
        HnStory.visible == 1, HnStory.posted_at >= start, HnStory.posted_at < stop,
    ).order_by(HnStory.first_collected_at, HnStory.id))
    return [
        Candidate("local:hn_story", url, row.title, row.text_plain or "", row.posted_at,
                  first_seen_at=row.first_collected_at, raw={"hn_id": row.id})
        for row in rows if relevant(row.title + " " + (row.text_plain or ""))
        if (url := public_url(row.url or row.hn_url) or public_url(row.hn_url))
    ]


def hn_url_key(url: str) -> tuple[str, str, str]:
    parts = urlsplit(url)
    return parts.netloc.lower(), parts.path or "/", parts.query


# Delays before each retry. Unlisted feeds are requested once.
RSS_BACKOFF = {"deepmind": (2,), "google-ai": (2, 5), "hnrss": (5,),
               "geekpark": (2, 5), "leiphone-ai": (2,)}


class RequestTrace:
    """HTTPX emits headers.complete after the whole header, an upper bound on TTFB."""

    def __init__(self, host):
        self.started = self.phase_start = time.monotonic()
        self.stage = "connection"
        self.data = {"host": host, "target_ip": None}

    def __call__(self, event, info):
        now = time.monotonic()
        action, _, state = event.rpartition(".")
        action = action.rsplit(".", 1)[-1]
        phase = {"connect_tcp": "tcp", "start_tls": "tls", "receive_response_headers": "headers",
                 "receive_response_body": "download"}.get(action)
        if not phase:
            return
        if state == "started":
            self.stage = phase
            self.phase_start = now
            if phase == "tcp":
                self.data.update(host=info["host"], target_ip=None)
        elif state in ("complete", "failed"):
            self.data[phase + "_ms"] = round((now - self.phase_start) * 1000)
            if state == "complete":
                self.stage = "http"
                if phase == "tcp":
                    self.peer(info["return_value"])
                elif phase == "headers":
                    self.data["time_to_headers_ms"] = round((now - self.started) * 1000)

    def peer(self, stream):
        try:
            address = stream.get_extra_info("server_addr") if stream else None
            if address:
                self.data["target_ip"] = address[0]
        except OSError:
            pass


class Sources:
    def __init__(self, client, settings, clock, sleep, start: int, stop: int):
        self.client = client
        self.settings = settings
        self.clock = clock
        self.sleep = sleep
        self.start = start
        self.stop = stop
        self.candidates: list[Candidate] = []
        self.ok = 0
        self.failed: dict[str, str] = {}
        self.http_errors: dict[str, int] = {}
        self.current_source = None
        self.requests = []
        self.failure_stages = {}
        self.deepmind_failures: list[dict] = []
        self.candidate_counts: dict[str, int] = {}
        self.skipped: dict[str, str] = {}
        self.github_requests = 0
        self.hf_requests = 0
        self.hf_throttled = False
        self.hf_details: dict[str, dict] = {}

    def get(self, url, *, attempt=1, **kwargs):
        trace = RequestTrace(urlsplit(url).hostname)
        data = trace.data
        data.update(source=self.current_source or data["host"], attempt=attempt)
        try:
            response = self.client.get(url, extensions={"trace": trace}, **kwargs)
            trace.peer(response.extensions.get("network_stream"))
            data["status"] = response.status_code
            trace.stage = "http"
            response.raise_for_status()
            return response
        except Exception as exc:
            data.update(stage=trace.stage, error=type(exc).__name__)
            self.failure_stages[data["source"]] = trace.stage
            if data["source"] == "deepmind" and isinstance(exc, (ConnectError, TimeoutException, RemoteProtocolError)):
                details = {key: data[key] for key in ("attempt", "stage", "host", "target_ip", "error")}
                if trace.stage == "tcp" and not data["target_ip"]:
                    try:
                        details["dns_addresses"] = sorted({
                            address[4][0] for address in socket.getaddrinfo(data["host"], 443, type=socket.SOCK_STREAM)
                        })
                    except OSError:
                        details["dns_addresses"] = []
                self.deepmind_failures.append(details)
            raise
        finally:
            data["total_ms"] = round((time.monotonic() - trace.started) * 1000)
            self.requests.append(data)
            logger.log(logging.WARNING if "error" in data else logging.INFO, "Digest HTTP %s", data)

    def record_failure(self, name: str, exc: Exception) -> None:
        self.failed[name] = type(exc).__name__
        if isinstance(exc, HTTPStatusError):
            self.http_errors[name] = exc.response.status_code

    def fetch(self, name, load):
        self.current_source = name
        try:
            batch = load()
        except Exception as exc:
            self.record_failure(name, exc)
            return
        finally:
            self.current_source = None
        seen = int(self.clock())
        for item in batch:
            item.first_seen_at = item.first_seen_at or seen
            self.candidates.append(item)
        self.candidate_counts[name] = len(batch)
        self.ok += 1

    def rss(self, source: str, url: str, vendor: str | None) -> list[Candidate]:
        delays = RSS_BACKOFF.get(source, ())
        options = {}
        if source == "geekpark":
            options["timeout"] = Timeout(12, read=30)
        if source in {"deepmind", "google-ai"}:
            options["headers"] = {"Connection": "close"}
        for attempt in range(1, len(delays) + 2):
            try:
                response = self.get(url, attempt=attempt, **options)
            except HTTPStatusError as exc:
                if source == "deepmind" or exc.response.status_code not in (502, 503, 504) or attempt > len(delays):
                    raise
            except (ConnectError, TimeoutException, RemoteProtocolError, ReadError):
                if attempt > len(delays):
                    raise
            else:
                try:
                    return parse_feed(response.content, source, url, vendor)
                except (ET.ParseError, ValueError) as exc:
                    self.failure_stages[source] = "parse"
                    self.requests[-1].update(stage="parse", error=type(exc).__name__)
                    logger.warning("Digest RSS source=%s attempt=%d stage=parse error=%s position=%s "
                                   "type=%s bytes=%d sha256=%s", source, attempt, type(exc).__name__,
                                   getattr(exc, "position", None), response.headers.get("content-type", "")[:80],
                                   len(response.content), hashlib.sha256(response.content).hexdigest())
                    if source != "leiphone-ai" or attempt > len(delays):
                        raise
            self.sleep(delays[attempt - 1])

    def hn_algolia(self) -> list[Candidate]:
        # The hourly collector's candidates retain priority over the supplemental matches.
        seen_ids = {item.raw["hn_id"] for item in self.candidates if "hn_id" in item.raw}
        seen_urls = {hn_url_key(item.url) for item in self.candidates if item.source == "local:hn_story"}
        output = []
        for query in HN_KEYWORDS:
            for page in range(3):
                data = self.get(HN_SEARCH, params={
                    "query": query, "tags": "story",
                    "numericFilters": f"points>=30,created_at_i>={self.start},created_at_i<{self.stop}",
                    "hitsPerPage": 100, "page": page,
                }).json()
                for hit in data["hits"]:
                    stamp = timestamp(hit.get("created_at_i"))
                    object_id = hit.get("objectID")
                    title = text_only(hit.get("title") or "")
                    if not (isinstance(object_id, str) and object_id.isascii() and object_id.isdecimal()
                            and stamp is not None and self.start <= stamp < self.stop and title):
                        continue
                    hn_id = int(object_id)
                    url = public_url(hit.get("url") or "") or f"https://news.ycombinator.com/item?id={hn_id}"
                    key = hn_url_key(url)
                    duplicate = hn_id in seen_ids or key in seen_urls
                    seen_ids.add(hn_id)
                    seen_urls.add(key)
                    if not duplicate:
                        output.append(Candidate("api:hn-algolia", url, title, text_only(hit.get("story_text") or ""),
                                                stamp, raw={"hn_id": hn_id}))
                if page + 1 >= data["nbPages"]:
                    break
            else:
                self.skipped[f"hn-algolia:{query}"] = "page_budget"
        return output

    def in_range(self, stamp):
        return stamp is not None and self.start <= stamp < self.stop + 86400

    def antigravity(self) -> list[Candidate]:
        page = BeautifulSoup(self.get(ANTIGRAVITY_CHANGELOG).content, "html.parser")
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
                if self.in_range(stamp):
                    query = urlencode({"tab": panel["data-panel-id"], "version": tag.lstrip("v")})
                    url = f"{ANTIGRAVITY_CHANGELOG}?{query}#{entry['id']}"
                    output.append(Candidate("official:antigravity", url,
                                            f"{heading.get_text(strip=True)} · {tag}",
                                            card.get_text(" ", strip=True), stamp,
                                            vendor="google", kind="tool_update"))
        return output

    def github(self, repo, vendor):
        output = []
        headers = {"Accept": "application/vnd.github+json"}
        if self.settings.github_token:
            headers["Authorization"] = f"Bearer {self.settings.github_token}"
        for page in range(1, 4):
            if self.github_requests >= self.settings.digest_github_budget:
                self.skipped[repo] = "budget"
                break
            self.github_requests += 1
            response = self.get(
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
                if row.get("draft") or row.get("prerelease") or not self.in_range(stamp) or not url or not title:
                    continue
                if repo == "openai/codex" and not re.fullmatch(r"(?:rust-)?v?\d+(?:\.\d+){2}", tag):
                    continue
                project = "Codex CLI" if repo == "openai/codex" else repo.split("/")[-1]
                output.append(Candidate("github:" + repo, url, f"{project} · {title}",
                                        row.get("body") or "", stamp, vendor=vendor, kind="tool_update", raw=row))
            if not rows or "next" not in response.links:
                break
        return output

    def openrouter(self):
        rows = self.get("https://openrouter.ai/api/v1/models").json()["data"]
        if not isinstance(rows, list):
            raise ValueError("无效模型列表")
        output = []
        for row in rows:
            stamp = timestamp(row.get("created"))
            identifier = row.get("id") or ""
            vendor, sep, slug = identifier.partition("/")
            if not self.in_range(stamp) or not sep or not vendor or not slug:
                continue
            name = row.get("name") or slug
            if ": " in name:
                name = name.split(": ", 1)[1]
            facts = {
                "context_length": row.get("context_length"), "pricing": row.get("pricing"),
                "architecture": row.get("architecture"),
            }
            output.append(Candidate("api:openrouter", "https://openrouter.ai/" + quote(identifier, safe="/:"),
                                    name, f"{row.get('description') or ''}\n{facts}", stamp,
                                    vendor=vendor, model=name, kind="model_data", raw=row))
        return output

    def hf_get(self, path, **kwargs):
        if self.hf_requests >= HF_REQUEST_BUDGET or self.hf_throttled:
            raise ValueError("HF 请求预算耗尽")
        if self.hf_requests:
            self.sleep(2)
        self.hf_requests += 1
        try:
            return self.get(HF_ROOT + path, **kwargs).json()
        except Exception as exc:
            self.hf_throttled = getattr(getattr(exc, "response", None), "status_code", None) == 429
            raise

    def hf_models(self, author=None):
        params = {"sort": "createdAt", "direction": -1, "limit": 100}
        if author:
            params["author"] = author
        rows = self.hf_get("/api/models", params=params)
        if not isinstance(rows, list):
            raise ValueError("无效 HF 模型列表")
        output = []
        for row in rows:
            identifier = row.get("id") or ""
            vendor, sep, model = identifier.partition("/")
            stamp = timestamp(row.get("createdAt"))
            if not (sep and model and self.in_range(stamp)):
                continue
            if author:
                if vendor.casefold() != author.casefold():
                    continue
                vendor, kind = EXECUTION_MODEL_PUBLISHERS[author], "execution_model"
            elif vendor.casefold() in MODEL_RELEASE_VENDORS:
                kind = "model_release"
            else:
                continue
            output.append(Candidate("api:hf-mirror", HF_ROOT + "/" + quote(identifier, safe="/"),
                                    model, published_at=stamp, vendor=vendor, model=model,
                                    kind=kind, raw=row))
        return output

    def enrich_hf(self):
        candidates = sorted(self.candidates, key=lambda item: (item.published_at or 0) >= self.stop)
        for item in candidates:
            identifier = item.raw.get("hugging_face_id") if item.source == "api:openrouter" else None
            if item.source == "api:hf-mirror":
                identifier = item.raw.get("id")
            if not isinstance(identifier, str) or "/" not in identifier:
                continue
            if identifier not in self.hf_details:
                if self.hf_requests >= HF_REQUEST_BUDGET or self.hf_throttled:
                    break
                try:
                    self.current_source = "hf-detail:" + identifier
                    detail = self.hf_get("/api/models/" + quote(identifier, safe="/"))
                    self.hf_details[identifier] = {
                        "parameters": (detail.get("safetensors") or {}).get("total"),
                        "license": [tag[8:] for tag in detail.get("tags", []) if tag.startswith("license:")],
                    }
                except Exception as exc:
                    self.record_failure("hf-detail:" + identifier, exc)
                    self.hf_details[identifier] = {}
                else:
                    self.ok += 1
                finally:
                    self.current_source = None
            facts = self.hf_details[identifier]
            item.raw = {**item.raw, "hf_details": facts}

    def collect(self, session):
        self.fetch("local:hn_story", lambda: local_stories(session, self.start, self.stop + 86400))
        session.rollback()  # Close the local read transaction before the network work.
        for source, url, vendor in RSS:
            self.fetch(source, lambda: self.rss(source, url, vendor))
        if "hnrss" in self.failed:
            self.fetch("hn-algolia", self.hn_algolia)
        self.fetch("antigravity", self.antigravity)
        self.fetch("openrouter", self.openrouter)
        self.fetch("hf-mirror", self.hf_models)
        for author in EXECUTION_MODEL_PUBLISHERS:
            self.fetch(f"hf-models:{author}", lambda: self.hf_models(author))
        for repo, vendor in REPOS.items():
            if not self.settings.github_token and repo != "openai/codex":
                self.skipped[repo] = "missing_token"
            elif self.github_requests >= self.settings.digest_github_budget:
                self.skipped[repo] = "budget"
            else:
                self.fetch(repo, lambda: self.github(repo, vendor))
        self.enrich_hf()
