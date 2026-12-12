import hashlib
import logging
from urllib.parse import urljoin
from xml.etree import ElementTree as ET

from httpx import ConnectError, HTTPStatusError, ReadError, RemoteProtocolError, Timeout, TimeoutException

from ..events import Candidate, public_url, relevant, text_only
from .common import timestamp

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

# Delays before each retry. Unlisted feeds are requested once.
RSS_BACKOFF = {"deepmind": (2,), "google-ai": (2, 5), "hnrss": (5,),
               "geekpark": (2, 5), "leiphone-ai": (2,)}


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


def rss(ctx, source: str, url: str, vendor: str | None) -> list[Candidate]:
    delays = RSS_BACKOFF.get(source, ())
    options = {}
    if source == "geekpark":
        options["timeout"] = Timeout(12, read=30)
    if source in {"deepmind", "google-ai"}:
        options["headers"] = {"Connection": "close"}
    for attempt in range(1, len(delays) + 2):
        try:
            response = ctx.get(url, attempt=attempt, **options)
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
                ctx.failure_stages[source] = "parse"
                ctx.requests[-1].update(stage="parse", error=type(exc).__name__)
                logger.warning("Digest RSS source=%s attempt=%d stage=parse error=%s position=%s "
                               "type=%s bytes=%d sha256=%s", source, attempt, type(exc).__name__,
                               getattr(exc, "position", None), response.headers.get("content-type", "")[:80],
                               len(response.content), hashlib.sha256(response.content).hexdigest())
                if source != "leiphone-ai" or attempt > len(delays):
                    raise
        ctx.sleep(delays[attempt - 1])
