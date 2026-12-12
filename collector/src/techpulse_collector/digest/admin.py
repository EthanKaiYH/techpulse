"""Local administrator commands. No public write endpoint."""

import time

from filelock import FileLock, Timeout
from sqlalchemy import select

from ..models import Delivery, DigestIssue, Subscription
from ..storage import make_engine, make_session_factory, schema_ready
from .delivery import ADDRESS, audience, sync_owner


def commands(sub):
    subscriptions = sub.add_parser("subscriptions", help="管理日报订阅").add_subparsers(dest="action", required=True)
    subscriptions.add_parser("list")
    for action in ("add", "remove"):
        subscriptions.add_parser(action).add_argument("address")
    deliveries = sub.add_parser("deliveries", help="查看和核对各地址投递结果").add_subparsers(dest="action", required=True)
    deliveries.add_parser("list").add_argument("day")
    resolve = deliveries.add_parser("resolve")
    resolve.add_argument("day")
    resolve.add_argument("address")
    resolve.add_argument("result", choices=["accepted", "failed"])


def manage(settings, args):
    if not settings.db_path.is_file() or not ADDRESS.fullmatch(settings.digest_to):
        print("请检查数据库和 TECHPULSE_DIGEST_TO")
        return 2
    engine = make_engine(settings.db_path)
    try:
        with FileLock(str(settings.db_path) + ".digest.lock", timeout=0):
            if not schema_ready(engine):
                print("请先执行 init-db")
                return 2
            with make_session_factory(engine).begin() as session:
                return apply(session, settings, args)
    except Timeout:
        print("日报任务繁忙，请稍后再试")
        return 1
    finally:
        engine.dispose()


def apply(session, settings, args):
    address = getattr(args, "address", "").strip().lower()
    if args.action != "list" and not ADDRESS.fullmatch(address):
        print("邮箱地址无效")
        return 2
    if args.command == "subscriptions":
        if args.action == "list":
            for addr, role in audience(session, settings).items():
                print(role, addr)
            return 0
        if address == settings.digest_to.lower():
            print("主收件人由 TECHPULSE_DIGEST_TO 管理")
            return 2
        active = int(args.action == "add")
        session.merge(Subscription(address=address, active=active, updated_at=int(time.time())))
        if not active:
            for row in session.scalars(select(Delivery).filter_by(address=address, status="pending")
                                       .where(Delivery.role != "owner")):
                row.status = "cancelled"
        print("已订阅" if active else "已退订")
        return 0
    issue = session.scalar(select(DigestIssue).filter_by(issue_date=args.day, recipient=settings.digest_to))
    if not issue:
        print("未找到该期")
        return 2
    if args.action == "list":
        for row in session.scalars(select(Delivery).filter_by(issue_id=issue.id)):
            print(row.address, row.status, row.attempts, row.error or "-")
        return 0
    row = session.get(Delivery, (issue.id, address))
    if not row or row.status not in ("unknown", "sending"):
        print("仅可核对结果不明的记录")
        return 2
    row.status, row.error = args.result, "manual"
    row.accepted_at = int(time.time()) if args.result == "accepted" else None
    sync_owner(issue, row)
    print("已记录核对结果")
    return 0
