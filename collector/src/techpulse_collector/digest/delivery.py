"""One immutable edition, independent SMTP outcomes for each envelope recipient."""

from datetime import date, datetime
from email.message import EmailMessage
from email.utils import format_datetime
from hashlib import sha256
import re
import smtplib
import ssl

from sqlalchemy import select

from ..models import Delivery, DigestIssue, Subscription
from .events import SHANGHAI, edition_label
from .transactions import writing

ADDRESS = re.compile(r"[A-Za-z0-9_+.%'-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")


def cc_recipients(primary: str, value: str) -> list[str]:
    """Unique Cc addresses in configured order. The To recipient is never repeated."""
    found: list[str] = []
    for addr in re.split(r"[,;，；]", value):
        addr = addr.strip()
        if addr and addr.lower() != primary.lower() and addr.lower() not in {a.lower() for a in found}:
            found.append(addr)
    return found


def mail_message(settings, issue, now, addresses=None):
    message = EmailMessage()
    message["From"] = settings.smtp_user
    message["To"] = addresses[0] if addresses else issue.recipient
    cc = addresses[1:] if addresses else cc_recipients(issue.recipient, settings.digest_cc)
    if cc:
        message["Cc"] = ", ".join(cc)
    message["Subject"] = "TechPulse AI 日报 · " + edition_label(date.fromisoformat(issue.issue_date))
    message["Date"] = format_datetime(datetime.fromtimestamp(now, SHANGHAI))
    fingerprint = sha256(f"{message['To']}:{issue.issue_date}".encode()).hexdigest()[:24]
    message["Message-ID"] = f"<techpulse-{fingerprint}@{settings.smtp_user.rsplit('@', 1)[-1]}>"
    message.set_content(issue.body_text)
    message.add_alternative(issue.body_html, subtype="html")
    return message


def send(settings, message):
    try:
        smtp = smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=30,
                                context=ssl.create_default_context())
    except smtplib.SMTPResponseException:
        raise
    except OSError as exc:
        # No DATA has gone over the wire, so this failure is safe to retry.
        raise smtplib.SMTPConnectError(421, b"connection failed") from exc
    try:
        try:
            smtp.login(settings.smtp_user, settings.smtp_password)
        except smtplib.SMTPResponseException:
            raise
        except OSError as exc:
            raise smtplib.SMTPConnectError(421, b"login connection failed") from exc
        refused = smtp.send_message(message, to_addrs=[a.addr_spec for key in ("To", "Cc")
                                                      if key in message for a in message[key].addresses])
        # DATA already succeeded. A failed QUIT must not trigger a resend.
        try:
            smtp.quit()
        except (OSError, smtplib.SMTPException):
            pass
        return refused
    finally:
        smtp.close()


def error_label(exc):
    code = getattr(exc, "smtp_code", None)
    return f"{type(exc).__name__} ({code})" if isinstance(code, int) else type(exc).__name__



def audience(session, settings):
    roles = {settings.digest_to.lower(): "owner"}
    for address in cc_recipients(settings.digest_to, settings.digest_cc):
        roles[address.lower()] = "cc"
    for row in session.scalars(select(Subscription).order_by(Subscription.address)):
        if row.active:
            roles.setdefault(row.address, "subscriber")
        elif roles.get(row.address) != "owner":
            roles.pop(row.address, None)
    return roles


def snapshot(session, settings, issue):
    for address, role in audience(session, settings).items():
        session.add(Delivery(issue_id=issue.id, address=address, role=role))


def exchange(settings, message, sender, addresses):
    """Return per-address (outcome, sanitized reason). Never infer success on disconnect."""
    try:
        refused = sender(settings, message)
    except smtplib.SMTPRecipientsRefused as exc:
        return {a: rejection(exc.recipients.get(a, (550,))[0]) for a in addresses}
    except smtplib.SMTPResponseException as exc:
        return {a: rejection(exc.smtp_code) for a in addresses}
    except OSError as exc:
        return {a: ("unknown", error_label(exc)) for a in addresses}
    return {a: rejection(refused[a][0]) if isinstance(refused, dict) and a in refused
            else ("accepted", None) for a in addresses}


def rejection(code):
    return ("pending" if 400 <= code < 500 else "failed", f"SMTP {code}")


def sync_owner(issue, row):
    if row.role == "owner":
        issue.status = {"accepted": "sent", "pending": "pending", "sending": "pending"}.get(row.status, "failed")
        issue.error, issue.sent_at = row.error, row.accepted_at


def deliver(settings, factory, issue_id, run_id, clock, sleep, sender, *, manual=False, target=None):
    with writing(factory) as session:
        issue = session.get(DigestIssue, issue_id)
        rows = list(session.scalars(select(Delivery).filter_by(issue_id=issue_id)))
        if not rows and issue.status != "sent":
            # Pre-upgrade editions have no evidence of which Cc addresses participated.
            state = issue.status
            if issue.attempts and state == "pending":
                state = "unknown"
            rows.append(Delivery(issue_id=issue_id, address=issue.recipient.lower(), role="owner",
                                 attempts=issue.attempts, status=state, error=issue.error))
            sync_owner(issue, rows[-1])
            session.add(rows[-1])
        roles = audience(session, settings)
        if target == issue.recipient.lower() and issue.status == "sent":
            return True
        if target and target not in roles:
            print("定向补发仅限当前订阅地址")
            return False
        if target and all(row.address != target for row in rows):
            rows.append(Delivery(issue_id=issue_id, address=target, role=roles[target], status="pending"))
            session.add(rows[-1])
        eligible = []
        ok = True
        for row in rows:
            if target and row.address != target:
                continue
            if row.status == "sending":
                row.status, row.error = "unknown", "interrupted"
                sync_owner(issue, row)
            if row.status == "unknown":
                ok = False
                print("投递结果不明，请核对后使用 deliveries resolve")
            elif row.address not in roles:
                if row.status == "pending":
                    row.status = "cancelled"
            elif row.status == "pending" or (manual and (row.status == "failed" or
                                                         (target and row.status == "cancelled"))):
                eligible.append(row)
        session.flush()
    group = [r for r in eligible if r.role != "subscriber" and roles[r.address] != "subscriber"]
    group.sort(key=lambda r: list(roles).index(r.address))
    batches = ([group] if group else []) + [[r] for r in eligible if r not in group]
    for batch in batches:
        addresses = [r.address for r in batch]
        wait = max((r.retry_at or 0 for r in batch), default=0) - int(clock())
        if wait > 0:
            sleep(min(wait, 60))
        for attempt in range(2):
            with writing(factory) as session:
                issue = session.get(DigestIssue, issue_id)
                message = mail_message(settings, issue, clock(), addresses)
                for address in addresses:
                    row = session.get(Delivery, (issue_id, address))
                    row.status, row.retry_at, row.error = "sending", None, None
                    row.attempts += 1
                    if row.role == "owner":
                        issue.attempts += 1
                        issue.run_id = run_id
                        sync_owner(issue, row)
            outcomes = exchange(settings, message, sender, addresses)
            retry = []
            with writing(factory) as session:
                issue = session.get(DigestIssue, issue_id)
                for address, (status, error) in outcomes.items():
                    row = session.get(Delivery, (issue_id, address))
                    if status == "pending" and attempt:
                        status = "failed"
                    row.status, row.error = status, error
                    if status == "accepted":
                        row.accepted_at = int(clock())
                    elif status == "pending":
                        row.retry_at = int(clock()) + 60
                        retry.append(address)
                    else:
                        ok = False
                    sync_owner(issue, row)
            if not retry:
                break
            addresses = retry
            sleep(60)
    return ok
