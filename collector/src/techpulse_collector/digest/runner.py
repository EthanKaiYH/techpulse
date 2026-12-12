"""Build immutable editions and send them with persisted delivery state."""

from contextlib import contextmanager
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from email.utils import format_datetime
from hashlib import sha256
from html import escape
import json
import re
import smtplib
import ssl
import time

from filelock import FileLock, Timeout
import httpx
from sqlalchemy import func, select, true, update

from ..models import AIEvent, DigestIssue, DigestRun, HnStory
from ..storage import make_engine, make_session_factory, run_lock, schema_ready
from ..translator import LLMClient
from .events import SECTIONS, SHANGHAI, article_version, edition_label, extract, public_text, window
from .revisions import prepare_edition, stored_version
from .selection import event_body, select_for_edition
from .sources import Sources

EDITION_SECTIONS = {**SECTIONS, "agent_delivery": "Agent 落地"}
SOURCE_NAMES = {
    "local:hn_story": "HN 本地库",
    "hnrss": "HN RSS",
    "hn-algolia": "HN Algolia",
    "openrouter": "OpenRouter",
    "hf-mirror": "Hugging Face 镜像",
    "hf-models:Qwen": "Qwen 模型仓库",
    "hf-models:deepseek-ai": "DeepSeek 模型仓库",
    "hf-models:MiniMaxAI": "MiniMax 模型仓库",
    "hf-models:zai-org": "GLM 模型仓库",
    "openai-news": "OpenAI News",
    "deepmind": "Google DeepMind",
    "google-ai": "Google AI",
    "github-changelog": "GitHub Changelog",
    "leiphone-ai": "雷峰网人工智能",
    "geekpark": "极客公园",
    "openai/codex": "Codex 官方更新日志",
    "antigravity": "Antigravity 官方更新日志",
}


@contextmanager
def writing(path, factory):
    deadline = time.monotonic() + 1600
    while True:
        with run_lock(path) as lock:
            if lock is not None:
                with factory.begin() as session:
                    yield session
                return
        if time.monotonic() >= deadline:
            raise TimeoutError("等待采集器释放数据库锁超时")
        time.sleep(1)


def source_warning(sources: Sources) -> str:
    labels: dict[str, None] = {}
    for source, error in sources.failed.items():
        name = ("Hugging Face 模型详情" if source.startswith("hf-detail:")
                else SOURCE_NAMES.get(source, source))
        code = sources.http_errors.get(source)
        reason = f"HTTP {code}" if code is not None else "读取失败"
        if code == 429:
            reason = "请求受限，HTTP 429"
        elif sources.failure_stages.get(source) == "tls":
            reason = "TLS 握手超时" if error.endswith("Timeout") else "TLS 握手失败"
        elif sources.failure_stages.get(source) == "parse" or error in {"ParseError", "JSONDecodeError"}:
            reason = "内容解析失败"
        elif error == "ConnectError":
            reason = "连接失败"
        elif error == "ConnectTimeout":
            reason = "连接超时"
        elif error == "ReadTimeout":
            reason = "响应超时"
        labels[f"{name}（{reason}）"] = None
    if not labels:
        return ""
    warning = f"本期部分来源未能完整获取：{'、'.join(labels)}。内容可能不完整。"
    if "hn-algolia" in sources.candidate_counts:
        count = sources.candidate_counts["hn-algolia"]
        warning += f"HN RSS 已改由 Algolia 补采，去重后新增 {count} 条候选。"
    return warning


def render(issue_date: date, events: list[AIEvent], warning: str = "") -> tuple[str, str]:
    title = "TechPulse AI 日报 · " + edition_label(issue_date)
    html = [f'<main style="max-width:640px;margin:auto;color:#193337;font-family:sans-serif">'
            f'<h1 style="color:#176b75">{escape(title)}</h1>']
    plain = [title]
    if warning:
        html.append(f"<p>{escape(warning)}</p>")
        plain.extend(["", warning])
    if not events:
        empty = "本期已获取的来源中没有符合条件的条目。" if warning else "本期没有符合条件的条目。"
        html.append(f"<p>{empty}</p>")
        plain.append(empty)
    for kind, section in EDITION_SECTIONS.items():
        matching = [event for event in events if event.event_type == kind]
        if not matching:
            continue
        html.append(f'<h2 style="border-top:1px solid #cedadb;padding-top:12px">{section}</h2><ul>')
        plain.extend(["", section])
        for event in matching:
            html.append(
                f'<li style="margin-bottom:12px"><a href="{escape(event.source_url, quote=True)}">'
                f"{escape(event.title)}</a>"
                + (f"<br>{escape(event.summary_zh)}" if event.summary_zh else "")
                + (f"<br>{escape(event.model_facts)}" if event.model_facts else "")
                + f"<br><small>{escape(event.source_id)}</small></li>"
            )
            plain.extend([value for value in (event.title, event.summary_zh, event.model_facts,
                                              event.source_id, event.source_url) if value])
            plain.append("")
        html.append("</ul>")
    html.append("</main>")
    return "\n".join(html), "\n".join(plain)


def model_facts(item) -> str | None:
    facts = []
    if item.source == "api:openrouter":
        context = item.raw.get("context_length")
        if type(context) is int and context > 0:
            facts.append(f"上下文 {context:,} tokens")
        pricing = item.raw.get("pricing") or {}
        for field, label in (("prompt", "输入"), ("completion", "输出")):
            price = pricing.get(field) if isinstance(pricing, dict) else None
            if isinstance(price, str) and re.fullmatch(r"\d+(?:\.\d+)?", price):
                facts.append(f"{label} {float(price) * 1_000_000:g} 美元/百万 tokens")
    detail = item.raw.get("hf_details") or {}
    amount = detail.get("parameters")
    if type(amount) is int and amount > 0:
        facts.append(f"参数量 {amount:,}")
    licenses = [term for term in detail.get("license", []) if re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", term)]
    if licenses:
        facts.append("许可证 " + ", ".join(licenses))
    return " · ".join(facts) or None


ADDRESS = re.compile(r"[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+")


def cc_recipients(primary: str, value: str) -> list[str]:
    """Unique Cc addresses in configured order. The To recipient is never repeated."""
    found: list[str] = []
    for addr in re.split(r"[,;，；]", value):
        addr = addr.strip()
        if addr and addr != primary and addr not in found:
            found.append(addr)
    return found


def mail_message(settings, issue, now):
    message = EmailMessage()
    message["From"] = settings.smtp_user
    message["To"] = issue.recipient
    cc = cc_recipients(issue.recipient, settings.digest_cc)
    if cc:
        message["Cc"] = ", ".join(cc)
    message["Subject"] = "TechPulse AI 日报 · " + edition_label(date.fromisoformat(issue.issue_date))
    message["Date"] = format_datetime(datetime.fromtimestamp(now, SHANGHAI))
    fingerprint = sha256(f"{issue.recipient}:{issue.issue_date}".encode()).hexdigest()[:24]
    message["Message-ID"] = f"<techpulse-{fingerprint}@{settings.smtp_user.rsplit('@', 1)[-1]}>"
    message.set_content(issue.body_text)
    message.add_alternative(issue.body_html, subtype="html")
    return message


def send(settings, message):
    smtp = smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=30,
                           context=ssl.create_default_context())
    try:
        smtp.login(settings.smtp_user, settings.smtp_password)
        refused = smtp.send_message(message)
        if message["To"] in refused:
            raise smtplib.SMTPRecipientsRefused(refused)
        # DATA already succeeded. A failed QUIT must not trigger a resend.
        try:
            smtp.quit()
        except (OSError, smtplib.SMTPException):
            pass
    finally:
        smtp.close()


def error_label(exc):
    code = getattr(exc, "smtp_code", None)
    return f"{type(exc).__name__} ({code})" if isinstance(code, int) else type(exc).__name__


def deliver(settings, factory, issue_id, run_id, clock, sleep, sender) -> bool:
    for attempt in range(2):
        with writing(settings.db_path, factory) as session:
            issue = session.get(DigestIssue, issue_id)
            issue.status, issue.run_id, issue.error = "pending", run_id, None
            issue.attempts += 1
            message = mail_message(settings, issue, clock())
        try:
            sender(settings, message)
        except (OSError, smtplib.SMTPException) as exc:
            with writing(settings.db_path, factory) as session:
                issue = session.get(DigestIssue, issue_id)
                issue.error = error_label(exc)
                issue.status = "pending" if attempt == 0 else "failed"
            if attempt == 0:
                sleep(60)
                continue
            return False
        with writing(settings.db_path, factory) as session:
            issue = session.get(DigestIssue, issue_id)
            issue.status, issue.sent_at, issue.error = "sent", int(clock()), None
        return True
    return False


def sent_events(session, recipient: str) -> list[AIEvent]:
    ids = func.json_each(DigestIssue.event_ids).table_valued("value")
    return list(session.scalars(
        select(AIEvent).select_from(DigestIssue).join(ids, true()).join(AIEvent, AIEvent.id == ids.c.value)
        .where(DigestIssue.recipient == recipient, DigestIssue.status == "sent", DigestIssue.sent_at.is_not(None))
        .order_by(DigestIssue.sent_at.desc(), DigestIssue.id.desc())
    ).unique())


def event_copy(event: AIEvent) -> AIEvent:
    # Edition formatting must not mutate a candidate or a previously sent snapshot.
    return AIEvent(**{column.key: getattr(event, column.key) for column in AIEvent.__table__.columns})


def assemble(settings, factory, issue_date, run_id, clock, sleep, client) -> int | None:
    start, stop = window(issue_date)
    sources = Sources(client, settings, clock, sleep, start, stop)
    with factory() as session:
        sources.collect(session)
        versions = set(session.scalars(select(AIEvent.dedup_key).where(AIEvent.dedup_key.like("article:%"))))
        old_urls = {item.url for item in sources.candidates
                    if item.published_at is not None and item.published_at < start}
        old_versions: dict[str, set[str]] = {}
        if old_urls:
            for event in session.scalars(select(AIEvent).where(
                AIEvent.source_url.in_(old_urls), ~AIEvent.dedup_key.like("edition:%"),
            )):
                old_versions.setdefault(event.source_url, set()).add(stored_version(event))
    notes = {"source_requests": sources.requests, "sources_failed": sources.failed, "sources_skipped": sources.skipped,
             "source_http_status": sources.http_errors, "source_candidate_counts": sources.candidate_counts,
             "hf_requests": sources.hf_requests, "duplicates": 0}
    notes["source_failure_stages"] = {k: v for k, v in sources.failure_stages.items() if k in sources.failed}
    if sources.deepmind_failures:
        notes["deepmind_connection_failures"] = sources.deepmind_failures
    network_ok = sources.ok - int("local:hn_story" not in sources.failed)
    if network_ok == 0:
        with writing(settings.db_path, factory) as session:
            run = session.get(DigestRun, run_id)
            run.sources_ok, run.sources_failed = sources.ok, len(sources.failed)
            run.github_requests, run.notes = sources.github_requests, json.dumps(notes)
        return None

    candidates = sorted(sources.candidates, key=lambda item: item.first_seen_at)
    llm = LLMClient(settings.llm_api_key, settings.llm_base_url, settings.llm_model) if settings.llm_api_key else None
    records = []
    calls = failures = 0
    try:
        # Stage today's items for tomorrow. Spend LLM budget on this edition first.
        for item in sorted(candidates, key=lambda item: (item.published_at or item.first_seen_at) >= stop):
            stamp = item.published_at if item.published_at is not None else item.first_seen_at
            title = public_text(item.title)
            facts = model_facts(item)
            fingerprint = article_version(item.url, title, item.body, facts)
            if stamp < start:
                # Feeds may leave the original publication date on edited articles.
                prior = old_versions.get(item.url)
                if not prior or fingerprint in prior:
                    continue
                stamp = start
            if stamp >= stop + 86400:
                continue
            day = datetime.fromtimestamp(stamp, SHANGHAI).date().isoformat()
            key = f"article:{day}:{fingerprint}"
            if key in versions:
                notes["duplicates"] += 1
                continue
            versions.add(key)
            client_for_item = llm if calls < settings.digest_llm_budget else None
            calls += int(client_for_item is not None)
            vendor, model, kind, summary, llm_status = extract(item, client_for_item)
            failures += int(llm_status == "failed")
            records.append(AIEvent(source_id=item.source, source_url=item.url, title=title,
                                   vendor=vendor, model_name=model, event_type=kind,
                                   summary_zh=public_text(summary) if summary else None,
                                   model_facts=facts, published_at=item.published_at,
                                   first_seen_at=item.first_seen_at, llm_status=llm_status, dedup_key=key,
                                   raw_json=json.dumps({**item.raw, "body": item.body,
                                                        "article_version": fingerprint,
                                                        "edition_stamp": stamp}, ensure_ascii=False)))
    finally:
        if llm:
            llm.close()

    with writing(settings.db_path, factory) as session:
        session.add_all(records)
        stamp = func.coalesce(func.json_extract(AIEvent.raw_json, "$.edition_stamp"),
                              AIEvent.published_at, AIEvent.first_seen_at)
        events = list(session.scalars(select(AIEvent).where(stamp >= start, stamp < stop)
                                     .where(~AIEvent.dedup_key.like("edition:%"))
                                     .order_by(stamp.desc(), AIEvent.id)))
        # Saved issues skip assembly. Update classification only in the new issue's time window.
        hn_bodies = dict(session.execute(select(HnStory.id, HnStory.text_plain).where(
            HnStory.posted_at >= start, HnStory.posted_at < stop, HnStory.text_plain.is_not(None),
        )).all())
        notes["edition_candidates"] = len(events)
        originals = {event.id: event for event in events}
        candidates, repeated = prepare_edition([event_copy(event) for event in events],
                                               sent_events(session, settings.digest_to),
                                               lambda event: event_body(event, hn_bodies))
        events = select_for_edition(candidates, hn_bodies)
        notes["previously_sent_duplicates"] = repeated
        for position, event in enumerate(events):
            original = originals[event.id]
            if (event.event_type, event.summary_zh, event.raw_json) == (
                original.event_type, original.summary_zh, original.raw_json,
            ):
                continue
            event.dedup_key = f"edition:{run_id}:{position}"
            event.id = None
            session.add(event)
        session.flush()
        notes["edition_selected"] = len(events)
        body_html, body_text = render(issue_date, events, source_warning(sources))
        issue = DigestIssue(issue_date=issue_date.isoformat(), recipient=settings.digest_to,
                            status="pending", body_html=body_html, body_text=body_text,
                            event_count=len(events), event_ids=json.dumps([event.id for event in events]),
                            run_id=run_id)
        session.add(issue)
        run = session.get(DigestRun, run_id)
        run.sources_ok, run.sources_failed = sources.ok, len(sources.failed)
        run.github_requests, run.notes = sources.github_requests, json.dumps(notes)
        run.events_new, run.llm_calls, run.llm_failed = len(records), calls, failures
        session.flush()
        return issue.id


def run_digest(settings, *, resend=None, clock=time.time, sleep=time.sleep,
               sender=send, transport=None) -> int:
    try:
        issue_date = date.fromisoformat(resend) if resend is not None else (
            datetime.fromtimestamp(clock(), SHANGHAI).date() - timedelta(days=1)
        )
        if resend is not None and issue_date.isoformat() != resend:
            raise ValueError
    except ValueError:
        print("补发日期须为 YYYY-MM-DD")
        return 2
    if not settings.smtp_password or not all(re.fullmatch(ADDRESS, addr) for addr in (
            settings.smtp_user, settings.digest_to, *cc_recipients(settings.digest_to, settings.digest_cc))):
        print("请配置有效的日报发件邮箱、SMTP 授权码和收件邮箱（抄送邮箱须为邮箱地址，多个用逗号分隔）")
        return 2

    # Serialize digest runs independently of the short shared database writes.
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    mutex = FileLock(str(settings.db_path) + ".digest.lock", timeout=0)
    try:
        with mutex:
            engine = make_engine(settings.db_path)
            try:
                if not schema_ready(engine):
                    print("数据库尚未迁移至当前版本，请先运行 init-db")
                    return 2
                factory = make_session_factory(engine)
                return execute(settings, factory, issue_date, resend is not None, clock, sleep, sender, transport)
            finally:
                engine.dispose()
    except Timeout:
        print("已有日报任务在执行")
        return 1


def execute(settings, factory, issue_date, manual, clock, sleep, sender, transport):
    day = issue_date.isoformat()
    with writing(settings.db_path, factory) as session:
        session.execute(update(DigestRun).where(DigestRun.status == "running")
                        .values(status="interrupted", finished_at=int(clock())))
        run = DigestRun(status="running", started_at=int(clock()))
        session.add(run)
        session.flush()
        run_id = run.id
        current = session.scalar(select(DigestIssue).where(
            DigestIssue.issue_date == day, DigestIssue.recipient == settings.digest_to,
        ))
        pending = list(session.scalars(select(DigestIssue.id).where(
            DigestIssue.recipient == settings.digest_to, DigestIssue.issue_date <= day,
            DigestIssue.status == "pending",
        ).order_by(DigestIssue.issue_date))) if not manual else []
        if manual and current and current.status != "sent":
            pending.append(current.id)
        has_current = current is not None
        current_status = current.status if current else None

    status, code, extra = "success", 0, {}
    try:
        for issue_id in pending:
            if not deliver(settings, factory, issue_id, run_id, clock, sleep, sender):
                status, code = "failed", 1
        if not manual and not has_current:
            with httpx.Client(transport=transport, follow_redirects=True, timeout=12) as client:
                issue_id = assemble(settings, factory, issue_date, run_id, clock, sleep, client)
            if issue_id is None or not deliver(settings, factory, issue_id, run_id, clock, sleep, sender):
                status, code = "failed", 1
        elif not pending:
            if manual and not has_current:
                status, code = "failed", 2
                extra["reason"] = "no_saved_issue"
                print(f"{day} 尚无已生成的期次")
            else:
                status = "skipped"
                extra["reason"] = current_status
                print(f"{day} " + {"sent": "已发送", "failed": "发送失败，等待手动补发"}.get(current_status, ""))
    except Exception as exc:
        status, code = "failed", 1
        extra["error"] = error_label(exc)
    with writing(settings.db_path, factory) as session:
        run = session.get(DigestRun, run_id)
        run.notes = json.dumps({**json.loads(run.notes), **extra}, ensure_ascii=False)
        if status == "success" and (run.sources_failed or run.llm_failed):
            status = "partial"
        run.status, run.finished_at = status, int(clock())
        failed_sources = run.sources_failed
    print(f"AI 日报 {day} run={run_id} status={status} sources_failed={failed_sources}")
    return code
