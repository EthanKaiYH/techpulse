from urllib.parse import urlsplit
from sqlalchemy import select

from ...models import HnStory
from ..events import Candidate, public_url, relevant, text_only
from .common import timestamp

HN_SEARCH = "https://hn.algolia.com/api/v1/search_by_date"
HN_KEYWORDS = ("LLM", "GPT", "Claude")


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


def hn_algolia(ctx) -> list[Candidate]:
    # The hourly collector's candidates retain priority over the supplemental matches.
    seen_ids = {item.raw["hn_id"] for item in ctx.candidates if "hn_id" in item.raw}
    seen_urls = {hn_url_key(item.url) for item in ctx.candidates if item.source == "local:hn_story"}
    output = []
    for query in HN_KEYWORDS:
        for page in range(3):
            data = ctx.get(HN_SEARCH, params={
                "query": query, "tags": "story",
                "numericFilters": f"points>=30,created_at_i>={ctx.start},created_at_i<{ctx.stop}",
                "hitsPerPage": 100, "page": page,
            }).json()
            for hit in data["hits"]:
                stamp = timestamp(hit.get("created_at_i"))
                object_id = hit.get("objectID")
                title = text_only(hit.get("title") or "")
                if not (isinstance(object_id, str) and object_id.isascii() and object_id.isdecimal()
                        and stamp is not None and ctx.start <= stamp < ctx.stop and title):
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
            ctx.skipped[f"hn-algolia:{query}"] = "page_budget"
    return output
