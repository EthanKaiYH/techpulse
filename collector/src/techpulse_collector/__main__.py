"""CLI 入口：init-db / run-once / seed-demo。

用法（PowerShell，从项目根）：
    $env:TECHPULSE_DB_PATH = Join-Path (Get-Location).Path 'var/techpulse.db'
    python -m techpulse_collector init-db --dataset live
    python -m techpulse_collector run-once [--smoke] [--hn-item-id <ID>]
    python -m techpulse_collector seed-demo
"""

from __future__ import annotations

import argparse
import sys

from .config import ConfigError, Settings
from .storage import InitDbError, init_db


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m techpulse_collector", description="TechPulse 采集 CLI"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init-db", help="建库/迁移并登记数据集类型（幂等）")
    p_init.add_argument("--dataset", choices=("live", "sample"), default="live")

    p_run = sub.add_parser("run-once", help="执行一轮采集（HN 发现/详情/关联/日观测）")
    p_run.add_argument(
        "--smoke",
        action="store_true",
        help="小样本模式：Top/New 各前 30，GitHub 预算上限 8",
    )
    p_run.add_argument(
        "--hn-item-id",
        type=int,
        default=None,
        help="额外补采一个公开 HN item（真实联调用）",
    )

    sub.add_parser("seed-demo", help="向 sample 库写入相对当前 UTC 日期的固定示例")
    from .digest.admin import commands
    commands(sub)
    digest = sub.add_parser("digest", help="生成和发送 AI 日报")
    digest.add_argument("--collect-only", action="store_true", help="仅采集候选，重跑仅重试尚未缓存的来源")
    digest.add_argument("--target", help="配合 --resend 定向补发到已订阅地址")
    digest.add_argument("--resend", metavar="YYYY-MM-DD", help="补发指定日期已生成的日报")

    sub.add_parser(
        "translate",
        help="手动补跑简介中文翻译（需要 TECHPULSE_LLM_API_KEY）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        settings = Settings.from_env(smoke=bool(getattr(args, "smoke", False)))
        if args.command in ("digest", "subscriptions", "deliveries"):
            settings.load_digest_env()
    except ConfigError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return 2
    if getattr(args, "hn_item_id", None) is not None:
        settings.extra_item_id = args.hn_item_id

    if args.command in ("subscriptions", "deliveries"):
        from .digest.admin import manage
        return manage(settings, args)

    if args.command == "init-db":
        try:
            result = init_db(settings.db_path, args.dataset)
        except InitDbError as exc:
            print(f"init-db 失败：{exc}", file=sys.stderr)
            return 1
        print(
            "init-db 完成：dataset={dataset} schema={schema_revision} db={db_path}".format(
                **result
            )
        )
        return 0

    if args.command == "run-once":
        from .pipeline import run_once  # 延迟导入：init-db 不依赖网络模块

        return run_once(settings)

    if args.command == "seed-demo":
        from .demo import seed_demo

        return seed_demo(settings)

    if args.command == "digest":
        from .digest.runner import run_digest

        return run_digest(settings, resend=args.resend, target=args.target, collect_only=args.collect_only)

    if args.command == "translate":
        if not settings.llm_api_key:
            print("未配置 TECHPULSE_LLM_API_KEY，跳过翻译", file=sys.stderr)
            return 2
        from .storage import make_engine, make_session_factory, run_lock
        from .translator import LLMClient, translate_phase

        with run_lock(settings.db_path) as lock:
            if lock is None:
                print("采集或维护任务正在运行")
                return 1
            engine = make_engine(settings.db_path)
            llm = LLMClient(settings.llm_api_key, settings.llm_base_url, settings.llm_model)
            try:
                with make_session_factory(engine)() as session:
                    stats = translate_phase(session, llm, settings.llm_budget)
            finally:
                llm.close()
                engine.dispose()
        print(
            f"translate 完成：待译 {stats['pending']}，翻译 {stats['translated']}，"
            f"失败 {stats['failed']}，预算外剩余 {stats['remaining']}"
        )
        return 0 if stats["failed"] == 0 else 1

    parser.error(f"未知命令：{args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
