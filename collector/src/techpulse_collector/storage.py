"""Storage layer: engine factory, cross-process lock, Alembic upgrade, init-db.

Rules from the plan:
- Every write connection enables foreign keys and a busy timeout.
- WAL is enabled once at init (persistent).
- The cross-process lock path is derived from the database path and serializes
  init-db / run-once / seed-demo across manual, scheduled and init entry points.
- Alembic is the only migration entry.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from filelock import FileLock, Timeout
from sqlalchemy import event, text
from sqlalchemy.engine import URL, Engine
from sqlalchemy.orm import Session, sessionmaker

from .models import Base, CollectionRun, CollectorState

PACKAGE_DIR = Path(__file__).resolve().parent  # .../collector/src/techpulse_collector
COLLECTOR_DIR = PACKAGE_DIR.parents[1]  # .../collector

CURRENT_SCHEMA_REVISION = "0004"

UTC = timezone.utc


def utcnow_ts() -> int:
    return int(datetime.now(UTC).timestamp())


def utc_date(ts: int) -> str:
    """UTC 自然日 YYYY-MM-DD。"""
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d")


def db_path_from_env(env: dict[str, str] | None = None) -> Path:
    from .config import ConfigError, Settings

    try:
        return Settings.from_env(env).db_path
    except ConfigError as exc:
        raise SystemExit(str(exc)) from exc


def lock_path_for(db_path: Path) -> Path:
    return db_path.parent / (db_path.name + ".lock")


def database_url(db_path: Path) -> URL:
    # URL.create 会正确转义含空格等特殊字符的 Windows 路径。
    return URL.create("sqlite", database=str(db_path))


def make_engine(db_path: Path, echo: bool = False) -> Engine:
    engine = sa.create_engine(
        database_url(db_path),
        echo=echo,
        connect_args={"timeout": 5.0},  # SQLite busy_timeout 秒数（py sqlite3 参数）
    )

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_conn, _record):  # noqa: ANN001
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA busy_timeout=5000")
        cur.close()

    return engine


def make_session_factory(engine: Engine) -> sessionmaker:
    return sessionmaker(bind=engine, expire_on_commit=False)


def upgrade_to_head(db_path: Path) -> None:
    """Alembic 是唯一迁移入口；对空文件或空目录同样适用。"""
    cfg = Config(str(COLLECTOR_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(COLLECTOR_DIR / "migrations"))
    cfg.set_main_option(
        "sqlalchemy.url",
        database_url(db_path).render_as_string(hide_password=False),
    )
    command.upgrade(cfg, "head")


def enable_wal(engine: Engine) -> None:
    with engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA journal_mode=WAL")
        conn.commit()


def get_state(session: Session, key: str) -> str | None:
    row = session.get(CollectorState, key)
    return row.value if row else None


def set_state(session: Session, key: str, value: str) -> None:
    row = session.get(CollectorState, key)
    if row is None:
        session.add(CollectorState(key=key, value=value))
    else:
        row.value = value


def get_state_json(session: Session, key: str, default=None):
    raw = get_state(session, key)
    if raw is None:
        return default
    return json.loads(raw)


def set_state_json(session: Session, key: str, value) -> None:
    set_state(session, key, json.dumps(value, ensure_ascii=False))


def delete_state(session: Session, key: str) -> None:
    row = session.get(CollectorState, key)
    if row is not None:
        session.delete(row)


def schema_ready(engine: Engine) -> bool:
    """healthz 口径：alembic_version 已到当前版本。"""
    try:
        with engine.connect() as conn:
            version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
        return version == CURRENT_SCHEMA_REVISION
    except sa.exc.SQLAlchemyError:
        return False


@contextmanager
def run_lock(db_path: Path):
    """跨进程写锁。拿到锁返回 lock 对象，忙时返回 None（调用方记 skipped_busy）。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    lock = FileLock(str(lock_path_for(db_path)), timeout=0)
    try:
        lock.acquire()
    except Timeout:
        yield None
        return
    try:
        yield lock
    finally:
        lock.release()


@contextmanager
def maintenance_lock(db_path):
    """Maintenance must exclude both independent jobs. Never wait holding one lock."""
    with run_lock(db_path) as collector:
        if collector is None:
            yield None
            return
        digest = FileLock(str(db_path) + ".digest.lock", timeout=0)
        try:
            digest.acquire()
        except Timeout:
            yield None
            return
        try:
            yield collector
        finally:
            digest.release()


class InitDbError(Exception):
    pass


def init_db(db_path: Path, dataset: str) -> dict:
    """建库：Alembic 迁移 + WAL + 数据集登记。幂等。"""
    if dataset not in ("live", "sample"):
        raise InitDbError(f"未知数据集类型：{dataset!r}（只支持 live / sample）")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with maintenance_lock(db_path) as lock:
        if lock is None:
            raise InitDbError("skipped_busy：同一数据库的另一个写进程持有锁")
        engine = make_engine(db_path)
        try:
            upgrade_to_head(db_path)
            enable_wal(engine)
            with engine.begin() as conn:
                row = conn.execute(
                    text("SELECT value FROM collector_state WHERE key='dataset'")
                ).first()
                if row is not None and row[0] != dataset:
                    raise InitDbError(
                        f"数据库已登记为 dataset={row[0]!r}，不能重复初始化为 {dataset!r}"
                        "（请换一个新文件）"
                    )
                conn.execute(
                    text(
                        "INSERT INTO collector_state(key, value) VALUES('dataset', :v) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
                    ),
                    {"v": dataset},
                )
            return {
                "db_path": str(db_path),
                "dataset": dataset,
                "schema_revision": CURRENT_SCHEMA_REVISION,
            }
        finally:
            engine.dispose()


def close_stale_running_runs(session: Session, now_ts: int) -> int:
    """上轮遗留 running 的运行记录结为 interrupted。"""
    runs = session.query(CollectionRun).filter(CollectionRun.status == "running").all()
    for run in runs:
        run.status = "interrupted"
        run.finished_at = now_ts
    return len(runs)
