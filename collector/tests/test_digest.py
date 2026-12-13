from datetime import UTC, date, datetime
from html import escape
from pathlib import Path
import json
import smtplib
from unittest.mock import Mock, patch

import httpx
import pytest
from sqlalchemy import func, select

from techpulse_collector.config import Settings
from techpulse_collector.digest.events import Candidate, article_version, extract, relevant, window
from techpulse_collector.digest.runner import assemble, mail_message, render, run_digest, send as smtp_send
from techpulse_collector.digest.sources import Sources, parse_feed
from techpulse_collector.models import Delivery, Checkpoint, AIEvent, CollectionRun, DigestIssue, DigestRun
from techpulse_collector.storage import init_db, make_engine, make_session_factory, run_lock

DAY = date(2026, 12, 1)
START, STOP = window(DAY)
NOW = STOP + 6 * 3600


def antigravity_page(*versions):
    entries = "".join(
        f'<article class="release-entry" id="rel-{tag}" data-release-time="{stamp * 1000}">'
        f'<h3>{tag}</h3><time>December 1, 2026</time><div class="rn-card">Fix bugs.</div></article>'
        for tag, stamp in versions
    )
    return httpx.Response(200, text='<section class="rn-panel" data-panel-id="hub">'
                                     '<h2 class="rn-panel-heading">Antigravity App</h2>'
                                     f'{entries}</section>')


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "digest.db"
    init_db(path, "live")
    engine = make_engine(path)
    try:
        yield Settings(Path(path), github_token="mock-token", smtp_user="sender@example.com",
                       smtp_password="mock-password", digest_to="reader@example.com"), make_session_factory(engine)
    finally:
        engine.dispose()


def transport(request):
    if request.url.host == "antigravity.google":
        return antigravity_page(("v1.0.0", START - 1))
    if request.url.host == "hn.algolia.com":
        return httpx.Response(200, json={"hits": [], "nbPages": 0})
    if request.url.host == "api.github.com":
        assert request.headers["Authorization"] == "Bearer mock-token"
        return httpx.Response(200, json=[{
            "name": "Stable", "published_at": "2026-12-01T02:00:00Z",
            "html_url": str(request.url.copy_with(query=None)).replace("api.github.com/repos", "github.com") + "/tag/stable",
        }, {"name": "Draft", "draft": True}])
    assert "Authorization" not in request.headers
    if request.url.host == "openrouter.ai":
        return httpx.Response(200, json={"data": [{
            "id": "openai/gpt-5.2", "name": "OpenAI: GPT-5.2", "created": START + 1,
        }, {
            "id": "google/gemini-3", "name": "Google: Gemini 3", "created": START + 2,
            "context_length": 100000, "pricing": {"prompt": "0.000001"},
            "hugging_face_id": "google/gemini-3",
        }]})
    if request.url.host == "hf-mirror.com":
        body = [] if request.url.path == "/api/models" else {
            "safetensors": {"total": 1000}, "tags": ["license:apache-2.0"],
        }
        return httpx.Response(200, json=body)
    items = "" if request.url.host != "openai.com" else """
       <item><title>Introducing GPT-5.2</title><link>https://openai.com/launch</link>
       <pubDate>Mon, 30 Nov 2026 16:00:01 GMT</pubDate></item>
       <item><title>AI contact private@example.com</title><link>https://openai.com/news</link>
       <pubDate>Tue, 01 Dec 2026 09:00:00 GMT</pubDate></item>
       <item><title>AI industry news</title><link>https://openai.com/other</link>
       <pubDate>Tue, 01 Dec 2026 09:00:00 GMT</pubDate></item>
       <item><title>AI tomorrow</title><link>https://openai.com/tomorrow</link>
       <pubDate>Tue, 01 Dec 2026 16:00:00 GMT</pubDate></item>"""
    return httpx.Response(200, text=f"<rss><channel>{items}</channel></rss>")


def test_window_atom_normalization_and_keywords():
    assert datetime.fromtimestamp(START, UTC).isoformat() == "2026-11-30T16:00:00+00:00"
    assert STOP - START == 86400
    entry, = parse_feed(b"""
        <feed xmlns="http://www.w3.org/2005/Atom"><entry>
        <title>Claude Sonnet 4.5</title><link href="/model"/><updated>2026-12-01T02:00:00Z</updated>
        </entry></feed>""", "atom", "https://example.org/feed", None)
    assert entry.title == "Claude Sonnet 4.5"
    assert entry.url == "https://example.org/model"
    assert START <= entry.published_at < STOP
    assert not relevant("Coalescing small writes on object storage")
    assert not relevant("Ai Weiwei exhibition")
    assert relevant("LLM evals") and relevant("新的多模态模型")
    version = article_version(entry.url, entry.title, entry.body, None)
    assert version == article_version(entry.url, entry.title, "  ", None)
    assert version != article_version(entry.url, entry.title, "Available today", None)


def test_llm_fallback_preserves_clear_model():
    item = Candidate("rss:openai", "https://example.org/launch", "Introducing GPT-5.2")
    client = Mock()
    client.chat_json.side_effect = ValueError()
    assert extract(item, client) == ("openai", "GPT-5.2", "model_release", None, "failed")
    client.chat_json.side_effect = None
    client.chat_json.return_value = {
        "vendor": "google", "model_name": "Gemini", "event_type": "model_release", "summary_zh": "发布了新模型",
    }
    vendor, model, *_ = extract(Candidate("rss:media", item.url, "AI 讨论会"), client)
    assert vendor is None and model is None


@pytest.mark.parametrize("initial_errors", [1, 2])
def test_retry_idempotence_and_manual_resend(db, initial_errors):
    settings, factory = db
    mail = []
    sleeps = []

    def sender(_, message):
        # SMTP and its sleep do not hold up the hourly collector.
        with run_lock(settings.db_path) as lock:
            assert lock is not None
        mail.append(message)
        if len(mail) <= initial_errors:
            raise smtplib.SMTPDataError(451, b"mock")
    kwargs = dict(clock=lambda: NOW, sleep=sleeps.append, sender=sender,
                  transport=httpx.MockTransport(transport))
    assert run_digest(settings, **kwargs) == int(initial_errors == 2)
    with factory() as session:
        issue = session.scalar(select(DigestIssue))
        events = [session.get(AIEvent, key) for key in json.loads(issue.event_ids)]
        assert issue.issue_date == "2026-12-01" and issue.attempts == 2
        assert issue.status == ("sent" if initial_errors == 1 else "failed")
        assert issue.event_count == 2
        assert [event.source_id for event in events if event.model_name == "GPT-5.2"] == ["rss:openai-news"]
        gemini, = [event for event in events if event.model_name == "Gemini 3"]
        assert "100,000" in gemini.model_facts and "apache-2.0" in gemini.model_facts
        assert "private@example.com" not in issue.body_html
        assert "AI tomorrow" not in issue.body_html
        assert all(event.source_url in issue.body_text for event in events)
        assert session.scalar(select(func.count()).select_from(CollectionRun)) == 0
        original = issue.body_text
    assert sleeps[-1] == 60 and sleeps.count(60) == 1
    assert run_digest(settings, **kwargs) == 0 and len(mail) == 2
    assert mail[0]["Message-ID"] == mail[1]["Message-ID"]
    assert "12 月 1 日刊" in str(mail[0]["Subject"])
    assert mail[0].get_content_type() == "multipart/alternative"
    assert run_digest(settings, resend="2026-12-01", **kwargs) == 0
    assert len(mail) == (3 if initial_errors == 2 else 2)
    assert mail[-1].get_body(preferencelist=("plain",)).get_content().strip() == original.strip()


@pytest.mark.parametrize(
    ("hn_status", "github_count", "llm_fails"),
    [(429, 5, False), (429, 0, False), (200, 0, False), (200, 5, True)],
)
def test_daily_digest_distinguishes_failed_and_empty_sources(
    db, monkeypatch, hn_status, github_count, llm_fails,
):
    settings, factory = db
    if llm_fails:
        settings.llm_api_key = "test-provider"
        client = Mock()
        client.chat_json.side_effect = ValueError("synthetic model failure")
        monkeypatch.setattr("techpulse_collector.digest.runner.LLMClient", Mock(return_value=client))

    def source_response(request):
        if request.url.host == "antigravity.google":
            return antigravity_page(("v1.0.0", START - 1))
        if request.url.host == "hnrss.org" and hn_status == 429:
            return httpx.Response(429, text="should-never-leak@example.com")
        if request.url.host == "hn.algolia.com":
            assert hn_status == 429
            return httpx.Response(200, json={"hits": [], "nbPages": 0})
        if request.url.host == "api.github.com":
            count = github_count if "/anthropics/claude-code/" in request.url.path else 0
            return httpx.Response(200, json=[{
                "name": f"Claude Code v2.0.{index}",
                "body": "Now supports retries and checkpoint recovery for agents.",
                "published_at": "2026-12-01T02:00:00Z",
                "html_url": f"https://github.com/anthropics/claude-code/releases/tag/v2.0.{index}",
            } for index in range(count)])
        if request.url.host == "openrouter.ai":
            return httpx.Response(200, json={"data": []})
        if request.url.host == "hf-mirror.com":
            return httpx.Response(200, json=[])
        return httpx.Response(200, text="<rss><channel></channel></rss>")

    sender = Mock()
    assert run_digest(settings, clock=lambda: NOW, sleep=lambda _: None, sender=sender,
                      transport=httpx.MockTransport(source_response)) == 0
    sender.assert_called_once()
    message = sender.call_args.args[1]
    failed = hn_status == 429
    with factory() as session:
        run = session.scalar(select(DigestRun))
        issue = session.scalar(select(DigestIssue))
        notes = json.loads(run.notes)
        assert run.status == ("partial" if failed or llm_fails else "success")
        assert issue.status == "sent"
        assert run.sources_failed == int(failed)
        assert (run.llm_failed > 0) == llm_fails
        assert notes["source_candidate_counts"]["local:hn_story"] == 0
        assert notes["source_candidate_counts"]["anthropics/claude-code"] == github_count
        if failed:
            assert notes["sources_failed"] == {"hnrss": "HTTPStatusError"}
            assert notes["source_http_status"] == {"hnrss": 429}
            assert "hnrss" not in notes["source_candidate_counts"]
            assert notes["source_candidate_counts"]["hn-algolia"] == 0
        else:
            assert notes["sources_failed"] == notes["source_http_status"] == {}
            assert notes["source_candidate_counts"]["hnrss"] == 0
            assert "hn-algolia" not in notes["source_candidate_counts"]
        if github_count:
            assert issue.event_count > 0

    for subtype in ("plain", "html"):
        body = message.get_body(preferencelist=(subtype,)).get_content()
        assert ("HN RSS（请求受限，HTTP 429）" in body) == failed
        assert "should-never-leak@example.com" not in body
        if github_count:
            assert "github.com/anthropics/claude-code/releases/tag/" in body
        else:
            empty = "本期已获取的来源中没有符合条件的条目。" if failed else "本期没有符合条件的条目。"
            assert empty in body


@pytest.mark.parametrize("recovers", [True, False])
def test_hn_rss_retries_connection_timeout_once(db, recovers):
    settings, factory = db
    attempts = []
    delays = []

    def source_response(request):
        if request.url.host == "hnrss.org":
            attempts.append(request)
            if len(attempts) == 1 or not recovers:
                raise httpx.ConnectTimeout("timeout", request=request)
        return transport(request)

    sender = Mock()
    assert run_digest(settings, clock=lambda: NOW, sleep=delays.append, sender=sender,
                      transport=httpx.MockTransport(source_response)) == 0
    assert len(attempts) == 2 and delays.count(5) == 1
    sender.assert_called_once()
    with factory() as session:
        run = session.scalar(select(DigestRun))
        issue = session.scalar(select(DigestIssue))
        notes = json.loads(run.notes)
        assert notes["source_http_status"] == {}
        assert notes["sources_failed"].get("hnrss") == (None if recovers else "ConnectTimeout")
        for body in (issue.body_html, issue.body_text):
            assert ("HN RSS（连接超时）" in body) == (not recovers)


@pytest.mark.parametrize("recovers", [True, False])
def test_deepmind_reconnect_records_failed_tls_peer(db, caplog, recovers):
    settings, factory = db
    delays = []
    attempts = []

    def source_response(request):
        if request.url.host != "deepmind.google":
            return transport(request)
        attempts.append(list(delays))
        assert request.headers["Connection"] == "close"
        if len(attempts) == 2 and recovers:
            return transport(request)
        trace = request.extensions["trace"]
        trace("connection.connect_tcp.started", {"host": "deepmind.google"})
        peer = Mock()
        peer.get_extra_info.return_value = ("216.239.34.21", 443)
        trace("connection.connect_tcp.complete", {"return_value": peer})
        trace("connection.start_tls.started", {})
        raise httpx.ConnectError("failed handshake", request=request)

    assert run_digest(settings, clock=lambda: NOW, sleep=delays.append, sender=Mock(),
                      transport=httpx.MockTransport(source_response)) == 0
    assert attempts == [[], [2]]
    assert "216.239.34.21" in caplog.text
    with factory() as session:
        notes = json.loads(session.scalar(select(DigestRun)).notes)
        assert notes["sources_failed"].get("deepmind") == (None if recovers else "ConnectError")
        assert notes["deepmind_connection_failures"] == [
            {"attempt": attempt, "stage": "tls", "host": "deepmind.google",
             "target_ip": "216.239.34.21", "error": "ConnectError"}
            for attempt in range(1, 2 if recovers else 3)
        ]


def test_stable_official_changelogs_and_non_text_models_in_edition(db):
    settings, _ = db

    def response(request):
        if request.url.host == "antigravity.google":
            return antigravity_page(("v2.3.0", START), ("v2.4.0-beta", START), ("v2.2.0", START - 1))
        if request.url.path == "/repos/openai/codex/releases":
            releases = [("rust-v1.2.0", False, False), ("rust-v1.3.0-beta", True, False),
                        ("rust-v1.4.0", True, False), ("rust-v1.5.0", False, True)]
            return httpx.Response(200, json=[
                {"tag_name": tag, "prerelease": preview, "draft": draft,
                 "body": "Bug fixes.", "published_at": "2026-12-01T02:00:00Z",
                 "html_url": f"https://github.com/openai/codex/releases/tag/{tag}"}
                for tag, preview, draft in releases
            ])
        if request.url.host in {"openai.com", "deepmind.google", "hnrss.org"}:
            title = {"openai.com": "Introducing GPT Image 2", "deepmind.google": "Introducing Lyria 3",
                     "hnrss.org": "Introducing GPT-7, leaked on HN"}[request.url.host]
            return httpx.Response(200, text=f"<rss><channel><item><title>{title}</title>"
                f"<link>https://{request.url.host}/launch</link><pubDate>2026-12-01T02:00:00Z</pubDate>"
                "</item></channel></rss>")
        return transport(request)

    assert run_digest(settings, clock=lambda: NOW, sleep=lambda _: None, sender=Mock(),
                      transport=httpx.MockTransport(response)) == 0
    _, events = edition(db, DAY.isoformat())
    assert {e.title for e in events if e.event_type == "model_release"} == {
        "Introducing GPT Image 2", "Introducing Lyria 3",
    }
    assert {e.title for e in events if e.event_type == "tool_update"} == {
        "Codex CLI · rust-v1.2.0", "Antigravity App · v2.3.0",
    }


@pytest.mark.parametrize(("kinds", "expected"), [
    (["tool_update", "tool_update"], "今日没有新模型发布，也没有行业新闻，本期只有工具更新。"),
    (["industry_news"], "今日没有新模型发布。"),
    (["execution_model"], "今日没有行业新闻。"),
    (["model_release", "industry_news"], ""),
    (["tool_update", "model_data"], "今日没有新模型发布，也没有行业新闻。"),
    (["tool_update", "agent_delivery"], "今日没有新模型发布，也没有行业新闻。"),
    ([], "今日没有新模型发布，也没有行业新闻。"),
])
def test_edition_note_for_missing_sections(kinds, expected):
    events = [AIEvent(event_type=kind, title="Example", source_url="https://example.org", source_id="test")
              for kind in kinds]
    for body in render(DAY, events, "部分来源未能完整获取"):
        assert "部分来源未能完整获取" in body
        assert body.count("今日没有") == int(bool(expected))
        assert expected in body
        assert ("只有工具更新" in body) == ("只有工具更新" in expected)
        assert body.count("Example") == len(events)


def test_execution_models_use_the_four_official_publishers_and_own_section(db):
    settings, _ = db
    models = {"Qwen": "Qwen-Image", "deepseek-ai": "DeepSeek-V4", "MiniMaxAI": "MiniMax-M3", "zai-org": "GLM-5"}
    authors = []

    def response(request):
        if request.url.host == "hf-mirror.com" and request.url.path == "/api/models":
            author = request.url.params.get("author")
            if not author:
                return httpx.Response(200, json=[{"id": "openai/OpenAI-Model", "createdAt": START + 1}])
            authors.append(author)
            model = models[author]
            return httpx.Response(200, json=[
                {"id": f"{author}/{model}", "createdAt": START + 1},
                {"id": f"unofficial/{model}", "createdAt": START + 1},
                {"id": f"{author}/{model}-old", "createdAt": START - 1},
            ])
        return transport(request)

    assert run_digest(settings, clock=lambda: NOW, sleep=lambda _: None, sender=Mock(),
                      transport=httpx.MockTransport(response)) == 0
    issue, events = edition(db, DAY.isoformat())
    assert authors == list(models)
    assert {event.model_name for event in events if event.event_type == "execution_model"} == set(models.values())
    assert "OpenAI-Model" in {event.model_name for event in events if event.event_type == "model_release"}
    for body in (issue.body_text, issue.body_html):
        assert "主力模型" in body and "执行层模型" in body
        assert "模型发布" not in body


def test_hn_algolia_uses_content_day_and_deduplicates_local_and_search_results(db):
    settings, _ = db
    requested = []

    def hit(hn_id, url, stamp=START + 1):
        return {"objectID": str(hn_id), "url": url, "created_at_i": stamp, "title": f"LLM {hn_id}"}

    def search(request):
        params = request.url.params
        query, page = params["query"], params["page"]
        requested.append((query, page))
        assert request.url.path == "/api/v1/search_by_date"
        assert params["tags"] == "story"
        assert params["numericFilters"] == f"points>=30,created_at_i>={START},created_at_i<{STOP}"
        hits = {
            ("LLM", "0"): [hit(10, "https://elsewhere.example/reposted"), hit(11, "http://local.example/post#part"),
                           hit(12, "https://new.example/post"), hit(13, None, STOP)],
            ("LLM", "1"): [hit(14, None, START)],
            ("GPT", "0"): [hit(12, "https://other.example/post"), hit(15, "https://new.example/post")],
        }.get((query, page), [])
        return httpx.Response(200, json={"nbPages": 2 if query == "LLM" else 1, "hits": hits})

    with httpx.Client(transport=httpx.MockTransport(search)) as client:
        sources = Sources(client, settings, lambda: NOW, lambda _: None, START, STOP)
        sources.candidates.append(Candidate("local:hn_story", "https://local.example/post", "Local LLM",
                                            raw={"hn_id": 10}))
        candidates = sources.hn_algolia()

    assert requested == [("LLM", "0"), ("LLM", "1"), ("GPT", "0"), ("Claude", "0")]
    assert [(item.raw["hn_id"], item.url) for item in candidates] == [
        (12, "https://new.example/post"), (14, "https://news.ycombinator.com/item?id=14"),
    ]


def test_no_network_leaves_hourly_state_alone(db):
    settings, factory = db

    def offline(request):
        raise httpx.ConnectError("offline", request=request)
    send = Mock()
    assert run_digest(settings, clock=lambda: NOW, sleep=lambda _: None, sender=send,
                      transport=httpx.MockTransport(offline)) == 1
    send.assert_not_called()
    with factory() as session:
        run = session.scalar(select(DigestRun))
        assert run.status == "failed" and run.sources_failed > 0
        notes = json.loads(run.notes)
        assert notes["sources_failed"]["hnrss"] == "ConnectError"
        assert notes["source_http_status"] == {}
        assert session.scalar(select(DigestIssue)) is None
        assert session.scalar(select(func.count()).select_from(CollectionRun)) == 0


def admin(settings, *args):
    from techpulse_collector.__main__ import build_parser
    from techpulse_collector.digest.admin import manage
    return manage(settings, build_parser().parse_args(args))


def test_crashed_pending_recovers_saved_edition(db):
    settings, factory = db
    send = Mock(side_effect=KeyboardInterrupt)
    kwargs = dict(clock=lambda: NOW, sleep=lambda _: None, sender=send,
                  transport=httpx.MockTransport(transport))
    with pytest.raises(KeyboardInterrupt):
        run_digest(settings, **kwargs)
    with factory() as session:
        issue = session.scalar(select(DigestIssue))
        assert issue.status == "pending" and issue.attempts == 1
        original = issue.body_html
    send.side_effect = None

    def no_refetch(request):
        pytest.fail(f"attempted to refetch {request.url}")
    kwargs["transport"] = httpx.MockTransport(no_refetch)
    assert run_digest(settings, **kwargs) == 1
    assert send.call_count == 1
    with factory() as session:
        assert session.scalar(select(Delivery.status)) == "unknown"
    assert admin(settings, "deliveries", "resolve", DAY.isoformat(), settings.digest_to, "failed") == 0
    assert run_digest(settings, resend=DAY.isoformat(), **kwargs) == 0
    with factory() as session:
        issue = session.scalar(select(DigestIssue))
        assert issue.status == "sent" and issue.attempts == 2
        assert issue.body_html == original
        assert list(session.scalars(select(DigestRun.status).order_by(DigestRun.id))) == ["interrupted", "failed", "success"]


def test_cc_header_from_env(db):
    settings, _ = db
    settings.load_digest_env({"TECHPULSE_DIGEST_CC": " second@example.com, third@example.com；second@example.com "})
    issue = DigestIssue(issue_date=DAY.isoformat(), recipient=settings.digest_to, body_html="<p>x</p>", body_text="x")
    message = mail_message(settings, issue, NOW)
    assert message["To"] == "reader@example.com"
    assert message["Cc"] == "second@example.com, third@example.com"
    settings.digest_cc = "reader@example.com"
    assert mail_message(settings, issue, NOW)["Cc"] is None


def test_invalid_cc_refuses_to_send(db, capsys):
    settings, _ = db
    settings.digest_cc = "second@example.com, not-an-address"
    send = Mock()
    assert run_digest(settings, clock=lambda: NOW, sleep=lambda _: None, sender=send,
                      transport=httpx.MockTransport(transport)) == 2
    send.assert_not_called()
    assert "抄送" in capsys.readouterr().out


def test_delivery_carries_cc_and_keeps_owner(db):
    settings, factory = db
    settings.digest_cc = "second@example.com"
    send = Mock()
    assert run_digest(settings, clock=lambda: NOW, sleep=lambda _: None, sender=send,
                      transport=httpx.MockTransport(transport)) == 0
    message = send.call_args.args[1]
    assert message["To"] == "reader@example.com" and message["Cc"] == "second@example.com"
    with factory() as session:
        assert session.scalar(select(DigestIssue)).recipient == "reader@example.com"


def feed_transport(*articles):
    def response(request):
        if request.url.host == "antigravity.google":
            return antigravity_page(("v1.0.0", START - 1))
        if request.url.host == "openrouter.ai":
            return httpx.Response(200, json={"data": []})
        if request.url.host in {"api.github.com", "hf-mirror.com"}:
            return httpx.Response(200, json=[])
        items = []
        for url, title, body, published_at in articles:
            feed = ("www.geekpark.net" if "media.example/" in url else
                    "hnrss.org" if "other.example/" in url else "blog.google")
            if request.url.host != feed:
                continue
            published_at = datetime.fromtimestamp(published_at, UTC).isoformat()
            items.append(f"<item><title>{escape(title)}</title><link>{escape(url)}</link>"
                         f"<description>{escape(body)}</description><pubDate>{published_at}</pubDate></item>")
        return httpx.Response(200, text=f"<rss><channel>{''.join(items)}</channel></rss>")
    return httpx.MockTransport(response)


def publish(db, offset, *articles, sender=None, resend=None):
    settings, _ = db
    assert not settings.llm_api_key
    return run_digest(settings, transport=feed_transport(*articles), sender=sender or Mock(),
                      clock=lambda: NOW + offset * 86400, sleep=lambda _: None, resend=resend)


def edition(db, day):
    _, factory = db
    with factory() as session:
        issue = session.scalar(select(DigestIssue).where(DigestIssue.issue_date == day))
        return issue, [session.get(AIEvent, key) for key in json.loads(issue.event_ids)]


@pytest.mark.parametrize(("claim", "label"), [
    ("Gemini 4 Live will be available in Google AI Studio on December 10.", "计划开放"),
    ("Starting December 10, Gemini 4 Live is available in Google AI Studio.", "计划开放"),
    ("Gemini 4 Live is rolling out in Google AI Studio.", "分批开放"),
    ("Gemini 4 Live is now available in Google AI Studio.", "已开放"),
])
def test_gemini_preview_and_announcement_keep_one_grounded_update(db, claim, label):
    preview = ("https://blog.google/teaser", "Google previews Gemini 4 Live", "", START)
    official = ("https://blog.google/gemini", "Introducing Gemini 4 Live and Gemini 4 Live Translate",
                claim, STOP)
    rewrite = ("https://media.example/launch", "Google announces Gemini 4 Live", "", STOP + 1)
    assert publish(db, 0, preview) == 0
    first, [old] = edition(db, "2026-12-01")
    assert publish(db, 1, official, rewrite) == 0
    second, [event] = edition(db, "2026-12-02")
    assert event.source_url == official[0] and event.model_name == "Gemini 4 Live"
    assert "相比上次" in event.summary_zh and "已宣布" in event.summary_zh
    assert f"Google AI Studio {label}" in event.summary_zh
    assert ("已开放" in second.body_text) == (label == "已开放")
    if label == "计划开放":
        assert "December 10" in second.body_text
    assert "预告" in first.body_text
    assert edition(db, "2026-12-01")[1][0].summary_zh == old.summary_zh
    assert publish(db, 2, (*official[:3], STOP + 86400)) == 0
    assert edition(db, "2026-12-03")[1] == []


def test_aws_same_event_different_media_skips_until_scope_expands(db):
    first = ("https://media.example/aws-first", "AWS lets customers run OpenAI and Anthropic models locally",
             "Customers can run OpenAI and Anthropic models on their own hardware.", START)
    rewrite = ("https://other.example/aws", "Run Anthropic and OpenAI models on AWS on-premises",
               "AWS customers can deploy both models locally.", STOP)
    update = ("https://other.example/aws-update", rewrite[1],
              rewrite[2] + " Local deployment is now available in eu-west-1.", STOP + 86400)
    assert publish(db, 0, first) == 0
    _, [original] = edition(db, "2026-12-01")
    assert original.source_id == "rss:geekpark"
    assert publish(db, 1, rewrite) == 0
    assert edition(db, "2026-12-02")[1] == []
    assert publish(db, 2, update) == 0
    _, [event] = edition(db, "2026-12-03")
    assert event.source_id == "rss:hnrss" and event.summary_zh == "相比上次：eu-west-1 已开放。"


def test_same_url_timestamp_only_and_later_body_edit_with_original_timestamp(db):
    url, title = "https://blog.google/same-url", "Google announces Gemini 4 Live"
    original = "Gemini 4 Live is now available in the Gemini app."
    assert publish(db, 0, (url, title, original, START)) == 0
    assert publish(db, 1, (url, title, original, STOP)) == 0
    assert edition(db, "2026-12-02")[1] == []
    assert publish(db, 2, (url, title, original + " Gemini 4 Live is now available on Android.", START)) == 0
    _, [event] = edition(db, "2026-12-03")
    assert event.published_at == START
    assert event.summary_zh == "相比上次：Android 已开放。"
    assert "Android" not in edition(db, "2026-12-01")[0].body_text


def test_separate_rollout_and_available_scopes_in_one_sentence(db):
    lead = ("https://blog.google/teaser", "Google previews Gemini 4 Live", "", START)
    launch = ("https://blog.google/launch", "Introducing Gemini 4 Live",
              "Gemini 4 Live is already available in the Gemini app for selected users, and is rolling out in Search. "
              "Gemini 4 Live Translate is now available in Google Translate.", STOP)
    assert publish(db, 0, lead) == 0
    assert publish(db, 1, launch) == 0
    _, [event] = edition(db, "2026-12-02")
    assert "Gemini 应用（部分用户） 已开放" in event.summary_zh
    assert "Google Search 分批开放" in event.summary_zh
    assert "Google Translate" not in event.summary_zh


def test_legacy_history_uses_visible_summary_and_ignores_other_recipients(db):
    settings, factory = db
    url = "https://blog.google/live"
    title = "Introducing Gemini 4 Live"
    body = "Gemini 4 Live is now available in the Gemini app."
    with factory.begin() as session:
        event = AIEvent(source_id="rss:google-ai", source_url=url, title=title, event_type="model_release",
                        raw_json=json.dumps({"body": body}), published_at=START, first_seen_at=START,
                        llm_status="skipped", dedup_key="legacy")
        first_run = DigestRun(status="success", started_at=NOW)
        session.add_all([event, first_run])
        session.flush()
        session.add(DigestIssue(issue_date="2026-12-01", recipient=settings.digest_to,
                                status="sent", sent_at=NOW, run_id=first_run.id, event_count=1,
                                event_ids=json.dumps([event.id]), body_text=title, body_html=title))
    assert publish(db, 1, (url, title, body, STOP)) == 0
    _, [updated] = edition(db, "2026-12-02")
    assert updated.summary_zh == "相比上次：Gemini 应用 已开放。"
    settings.digest_to = "another@example.com"
    assert publish(db, 2, (url, title, body, STOP + 86400)) == 0
    _, [first_for_new_reader] = edition(db, "2026-12-03")
    assert "相比上次" not in first_for_new_reader.summary_zh


def test_similar_titles_for_different_variants_and_uncertain_events_are_kept(db):
    assert publish(db, 0, ("https://blog.google/live", "Introducing Gemini 4 Live", "", START)) == 0
    assert publish(db, 1,
                   ("https://blog.google/translate", "Introducing Gemini 4 Live Translate", "", STOP),
                   ("https://blog.google/search", "Gemini launch", "", STOP),
                   ("https://blog.google/studio", "Gemini launch", "", STOP)) == 0
    # Unidentified articles remain candidates and still go through normal editorial selection.
    _, [event] = edition(db, "2026-12-02")
    assert event.model_name == "Gemini 4 Live Translate"
    _, factory = db
    with factory() as session:
        assert len(list(session.scalars(select(AIEvent).where(AIEvent.title == "Gemini launch")))) == 2


@pytest.mark.parametrize("failure", [smtplib.SMTPDataError(451, b"mock"), KeyboardInterrupt()])
def test_failed_or_pending_issue_is_not_a_baseline_and_can_retry(db, failure):
    article = ("https://blog.google/live", "Introducing Gemini 4 Live", "", START)
    sender = Mock(side_effect=failure)
    if isinstance(failure, KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            publish(db, 0, article, sender=sender)
    else:
        assert publish(db, 0, article, sender=sender) == 1
    before, [event] = edition(db, "2026-12-01")
    assert before.status in {"failed", "pending"} and before.sent_at is None

    # Unknown SMTP results are quarantined. The next issue can still be sent.
    sender.side_effect = None
    assert publish(db, 1, (*article[:3], STOP), sender=sender) == int(before.status == "pending")
    repeated, [new_event] = edition(db, "2026-12-02")
    assert repeated.status == "sent" and repeated.sent_at is not None
    assert new_event.source_url == event.source_url
    if before.status == "pending":
        assert admin(db[0], "deliveries", "resolve", DAY.isoformat(), db[0].digest_to, "failed") == 0
    assert publish(db, 1, resend="2026-12-01") == 0
    retried, [same_event] = edition(db, "2026-12-01")
    assert retried.status == "sent" and retried.body_text == before.body_text and same_event.id == event.id
    assert publish(db, 2, (*article[:3], STOP + 86400)) == 0
    assert edition(db, "2026-12-03")[1] == []


def test_smtp_cc_acceptance_does_not_mark_refused_primary_sent(db):
    settings, _ = db
    settings.digest_cc = "cc@example.com"
    with patch("techpulse_collector.digest.delivery.smtplib.SMTP_SSL") as smtp:
        smtp.return_value.send_message.return_value = {settings.digest_to: (550, b"mock")}
        assert publish(db, 0, ("https://blog.google/live", "Introducing Gemini 4 Live", "", START),
                       sender=smtp_send) == 1
    issue, _ = edition(db, "2026-12-01")
    assert issue.status == "failed" and issue.sent_at is None


def test_unsent_preview_does_not_hide_candidate_in_later_assembly(db):
    settings, factory = db
    for offset in (0, 1):
        stamp = START + offset * 86400
        day = date(2026, 12, 1 + offset)
        now = NOW + offset * 86400
        with factory.begin() as session:
            run = DigestRun(status="running", started_at=now)
            session.add(run)
            session.flush()
            run_id = run.id
        article = ("https://blog.google/live", "Introducing Gemini 4 Live", "", stamp)
        with httpx.Client(transport=feed_transport(article)) as client:
            assemble(settings, factory, day, run_id, lambda: now, lambda _: None, client)
        issue, [event] = edition(db, day.isoformat())
        assert issue.status == "pending" and issue.attempts == 0 and issue.sent_at is None
        assert event.source_url == article[0]


@pytest.mark.parametrize("recover", [True, False])
def test_digest_rss_backoff_and_diagnostics(db, caplog, recover):
    settings, factory = db
    attempts = {}
    delays = []

    def handler(request):
        host = request.url.host
        attempts[host] = count = attempts.get(host, 0) + 1
        trace = request.extensions["trace"]
        if host == "blog.google":
            assert request.url.path == "/innovation-and-ai/technology/ai/rss/"
            if not recover or count < 3:
                trace("connection.start_tls.started", {})
                trace("connection.start_tls.failed", {})
                raise httpx.ConnectError("TLS", request=request)
        if host == "www.geekpark.net":
            assert request.extensions["timeout"]["read"] == 30
            assert request.extensions["timeout"]["connect"] == 12
            if not recover or count < 3:
                trace("http11.receive_response_body.started", {})
                trace("http11.receive_response_body.failed", {})
                raise httpx.ReadTimeout("slow", request=request)
        if host == "www.leiphone.com" and (count == 1 or not recover):
            return httpx.Response(200, text="<rss>private-body")
        if host == "hnrss.org" and (count == 1 or not recover):
            return httpx.Response(502)
        if host == "hn.algolia.com":
            return httpx.Response(200, json={"hits": [], "nbPages": 0})
        return transport(request)

    assert run_digest(settings, clock=lambda: NOW, sleep=delays.append, sender=Mock(),
                      transport=httpx.MockTransport(handler)) == 0
    assert attempts["blog.google"] == attempts["www.geekpark.net"] == 3
    assert attempts["hnrss.org"] == attempts["www.leiphone.com"] == 2
    assert delays[:6] == [2, 5, 2, 2, 5, 5]
    assert ("hn.algolia.com" in attempts) == (not recover)
    with factory() as session:
        run = session.scalar(select(DigestRun))
        notes = json.loads(run.notes)
        assert "private-body" not in caplog.text + run.notes
        assert "sha256=" in caplog.text
        calls = [r for r in notes["source_requests"] if r["source"] == "geekpark"]
        assert [r["attempt"] for r in calls] == [1, 2, 3]
        assert calls[0]["stage"] == "download" and "download_ms" in calls[0]
        assert notes["source_failure_stages"] == ({} if recover else {
            "geekpark": "download", "google-ai": "tls", "leiphone-ai": "parse", "hnrss": "http"})
        issue = session.scalar(select(DigestIssue))
        for reason in ("TLS 握手失败", "响应超时", "内容解析失败", "HTTP 502"):
            assert (reason in issue.body_html) == (not recover)


def test_private_subscribers_partial_retry_and_target(db):
    settings, factory = db
    settings.digest_cc = "cc@example.com,old@example.com"
    for action, addr in [("remove", "old"), ("add", "private"), ("add", "PRIVATE")]:
        assert admin(settings, "subscriptions", action, addr + "@example.com") == 0
    assert admin(settings, "subscriptions", "remove", settings.digest_to) == 2
    assert admin(settings, "subscriptions", "add", "bad@example.org,extra") == 2
    kwargs = dict(clock=lambda: NOW, sleep=lambda _: None, transport=httpx.MockTransport(transport))
    with patch("techpulse_collector.digest.delivery.smtplib.SMTP_SSL") as smtp:
        deliver = smtp.return_value.send_message
        deliver.side_effect = [{"cc@example.com": (451, b"temporary")}, {}, {}]
        assert run_digest(settings, **kwargs) == 0
        assert [c.kwargs["to_addrs"] for c in deliver.call_args_list] == [
            [settings.digest_to, "cc@example.com"], ["cc@example.com"], ["private@example.com"]]
        assert "Cc" not in deliver.call_args.args[0]
        assert settings.digest_to not in str(deliver.call_args.args[0])
    with factory() as session:
        assert dict(session.execute(select(Delivery.address, Delivery.attempts)).all()) == {
            settings.digest_to: 1, "cc@example.com": 2, "private@example.com": 1}
        body = session.scalar(select(DigestIssue.body_text))
    assert admin(settings, "subscriptions", "remove", "private@example.com") == 0
    assert admin(settings, "subscriptions", "add", "new@example.com") == 0
    send = Mock()
    kwargs.update(resend=DAY.isoformat(), sender=send)
    assert run_digest(settings, target="private@example.com", **kwargs) == 1
    assert run_digest(settings, target="new@example.com", **kwargs) == 0
    assert run_digest(settings, target="new@example.com", **kwargs) == 0
    send.assert_called_once()
    msg = send.call_args.args[1]
    assert msg["To"] == "new@example.com" and "Cc" not in msg
    assert msg.get_body(preferencelist=("plain",)).get_content().strip() == body.strip()


def test_permanent_cc_rejection_preserves_owner_and_retries_only_cc(db):
    settings, factory = db
    settings.digest_cc = "cc@example.com"
    send = Mock(side_effect=[{"cc@example.com": (550, b"permanent")}, {}])
    kwargs = dict(clock=lambda: NOW, sleep=lambda _: None, transport=httpx.MockTransport(transport), sender=send)
    assert run_digest(settings, **kwargs) == 1
    send.assert_called_once()
    with factory() as session:
        assert session.scalar(select(DigestIssue.status)) == "sent"
        assert session.scalar(select(Delivery.status).filter_by(role="cc")) == "failed"
    assert run_digest(settings, resend=DAY.isoformat(), **kwargs) == 0
    assert send.call_count == 2 and send.call_args.args[1]["To"] == "cc@example.com"


def test_interrupted_analysis_reuses_inputs(db):
    settings, factory = db
    settings.llm_api_key = "mock"
    calls = []
    def analysis(item, llm):
        calls.append(item.url)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return None, None, "industry_news", None, "ok"
    kwargs = dict(clock=lambda: NOW, sleep=lambda _: None, transport=httpx.MockTransport(transport), sender=Mock())
    with patch("techpulse_collector.digest.runner.extract", side_effect=analysis):
        with pytest.raises(KeyboardInterrupt):
            run_digest(settings, **kwargs)
        with factory() as session:
            assert session.scalar(select(func.count()).select_from(Checkpoint)) > 5
            assert not session.scalar(select(DigestIssue))
        kwargs["transport"] = httpx.MockTransport(lambda request: pytest.fail(str(request.url)))
        assert run_digest(settings, **kwargs) == 0
    assert calls.count(calls[0]) == 1
    with factory() as session:
        assert not session.scalar(select(Checkpoint))
        notes = json.loads(session.scalar(select(DigestRun.notes).order_by(DigestRun.id.desc())))
        assert notes["analysis_reused"] == 1
        assert notes["source_metrics"]["openai-news"]["status"] == "cached"


def test_collect_only_refetches_failed_source_without_publishing(db):
    settings, factory = db
    send = Mock()
    def failing(request):
        if request.url.host == "openai.com":
            raise httpx.ConnectError("mock")
        return transport(request)
    kwargs = dict(clock=lambda: NOW, sleep=lambda _: None, sender=send)
    settings.smtp_password = ""
    assert run_digest(settings, collect_only=True, transport=httpx.MockTransport(failing), **kwargs) == 1
    with factory() as session:
        assert session.scalar(select(Checkpoint)) and not session.scalar(select(DigestIssue))
    def recover(request):
        if request.url.host != "openai.com":
            pytest.fail(str(request.url))
        return transport(request)
    assert run_digest(settings, collect_only=True, transport=httpx.MockTransport(recover), **kwargs) == 0
    send.assert_not_called()
    settings.smtp_password = "mock"
    assert run_digest(settings, transport=httpx.MockTransport(lambda req: pytest.fail(str(req.url))), **kwargs) == 0
    send.assert_called_once()
    with factory() as session:
        assert session.scalar(select(DigestIssue.event_count)) == 2


def test_crash_after_event_commit_replays_without_duplicates(db):
    settings, factory = db
    kwargs = dict(clock=lambda: NOW, sleep=lambda _: None, sender=Mock(),
                  transport=httpx.MockTransport(transport))
    with patch("techpulse_collector.digest.runner.render", side_effect=KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            run_digest(settings, **kwargs)
    with factory() as session:
        count = session.scalar(select(func.count()).select_from(AIEvent))
        assert count > 0 and not session.scalar(select(DigestIssue))
    kwargs["transport"] = httpx.MockTransport(lambda req: pytest.fail(str(req.url)))
    assert run_digest(settings, **kwargs) == 0
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(AIEvent)
                              .where(AIEvent.dedup_key.like("article:%"))) == count
        assert session.scalar(select(DigestIssue.event_count)) == 2
