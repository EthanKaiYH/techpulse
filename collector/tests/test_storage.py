"""存储层测试：建库幂等、数据集保护、外键、复合键 NOT NULL、跨进程锁、UTC 日期。"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from filelock import FileLock
from sqlalchemy.exc import IntegrityError

from techpulse_collector.models import (
    CollectionRun,
    RepoLinkCandidate,
    StoryRepo,
)
from techpulse_collector.storage import (
    InitDbError,
    close_stale_running_runs,
    init_db,
    lock_path_for,
    make_engine,
    make_session_factory,
    run_lock,
    utc_date,
)

EXPECTED_TABLES = {
    "alembic_version",
    "hn_item_work",
    "hn_story",
    "github_repo",
    "repo_link_candidate",
    "story_repo",
    "repo_snapshot_daily",
    "collection_run",
    "collection_error",
    "collector_state",
}


def test_init_db_idempotent_and_wal(tmp_path):
    db = tmp_path / "dir with space" / "tp.db"
    r1 = init_db(db, "sample")
    r2 = init_db(db, "sample")
    assert r1["schema_revision"] == r2["schema_revision"] == "0004"
    assert r1["dataset"] == "sample"
    engine = make_engine(db)
    try:
        with engine.connect() as conn:
            mode = conn.exec_driver_sql("PRAGMA journal_mode").scalar()
            tables = {
                row[0]
                for row in conn.exec_driver_sql(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
        assert mode == "wal"
        assert EXPECTED_TABLES <= tables
    finally:
        engine.dispose()


def test_init_db_on_empty_file(tmp_path):
    """空文件建库：先 touch 一个 0 字节文件再初始化。"""
    db = tmp_path / "empty file.db"
    db.write_bytes(b"")
    r = init_db(db, "live")
    assert r["schema_revision"] == "0004"
    engine = make_engine(db)
    try:
        with engine.connect() as conn:
            tables = {
                row[0]
                for row in conn.exec_driver_sql(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
        assert EXPECTED_TABLES <= tables
    finally:
        engine.dispose()


def test_init_db_dataset_conflict(tmp_path):
    db = tmp_path / "conflict.db"
    init_db(db, "sample")
    with pytest.raises(InitDbError, match="dataset"):
        init_db(db, "live")


def test_foreign_keys_enforced(tmp_path):
    db = tmp_path / "fk.db"
    init_db(db, "live")
    engine = make_engine(db)
    factory = make_session_factory(engine)
    try:
        with factory() as session:
            session.add(StoryRepo(story_id=111, repo_id=222, first_seen_at=1))
            with pytest.raises(IntegrityError):
                session.commit()
    finally:
        engine.dispose()


def test_composite_pk_members_not_null(tmp_path):
    db = tmp_path / "pk.db"
    init_db(db, "live")
    engine = make_engine(db)
    factory = make_session_factory(engine)
    try:
        with factory() as session:
            # repo_link_candidate.requested_key 是组合键成员，显式 NOT NULL
            session.add(
                RepoLinkCandidate(
                    story_id=1,
                    requested_key=None,
                    original_url="https://github.com/a/b",
                    source="url",
                    status="pending",
                    due_at=1,
                )
            )
            with pytest.raises(IntegrityError):
                session.commit()
    finally:
        engine.dispose()


def test_run_lock_mutual_exclusion(tmp_path):
    db = tmp_path / "lock.db"
    init_db(db, "live")
    with FileLock(str(lock_path_for(db))):
        with run_lock(db) as acquired:
            assert acquired is None, "锁被占用时应返回 None（skipped_busy）"
    with run_lock(db) as acquired:
        assert acquired is not None, "锁释放后应能拿到"


def test_stale_running_closed_as_interrupted(tmp_path):
    db = tmp_path / "stale.db"
    init_db(db, "live")
    engine = make_engine(db)
    factory = make_session_factory(engine)
    try:
        with factory() as session:
            session.add(
                CollectionRun(
                    status="running", mode="general", dataset="live", started_at=1
                )
            )
            session.commit()
        with factory() as session:
            closed = close_stale_running_runs(session, 999)
            session.commit()
            assert closed == 1
            run = session.query(CollectionRun).one()
            assert run.status == "interrupted"
            assert run.finished_at == 999
        # 再次清理应无残留
        with factory() as session:
            assert close_stale_running_runs(session, 1000) == 0
    finally:
        engine.dispose()


def test_utc_date_boundaries():
    day = int(datetime(2026, 11, 30, 23, 59, 59, tzinfo=timezone.utc).timestamp())
    assert utc_date(day) == "2026-11-30"
    next_day = day + 2
    assert utc_date(next_day) == "2026-12-01"


def test_v3_upgrade_keeps_snapshots_without_fabricating_deliveries(tmp_path):
    import sqlite3
    from alembic import command
    from alembic.config import Config
    from techpulse_collector.storage import COLLECTOR_DIR, database_url

    db = tmp_path / "v3.db"
    config = Config(str(COLLECTOR_DIR / "alembic.ini"))
    config.set_main_option("script_location", str(COLLECTOR_DIR / "migrations"))
    config.set_main_option("sqlalchemy.url", str(database_url(db)))
    command.upgrade(config, "0003")
    conn = sqlite3.connect(db)
    try:
        conn.execute("INSERT INTO digest_run (id, status, started_at, notes) VALUES (1,'success',1,'{}')")
        conn.execute("""INSERT INTO digest_issue
            (issue_date,recipient,status,event_count,event_ids,attempts,body_html,body_text,run_id)
            VALUES ('2026-12-01','owner@example.org','sent',0,'[]',1,'<p>archive</p>','archive',1)""")
        conn.commit()
        init_db(db, "live")
        assert conn.execute("SELECT body_html,status FROM digest_issue").fetchall() == [("<p>archive</p>", "sent")]
        assert conn.execute("SELECT count(*) FROM digest_delivery").fetchone() == (0,)
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    finally:
        conn.close()


def test_independent_jobs_and_exclusive_maintenance(tmp_path):
    import subprocess
    import sys
    from techpulse_collector.digest.transactions import writing
    from techpulse_collector.models import DigestRun

    db = tmp_path / "jobs.db"
    init_db(db, "live")
    engine = make_engine(db)
    child = subprocess.Popen([sys.executable, "-c", """
import sys
from filelock import FileLock
with FileLock(sys.argv[1]):
    print('ready', flush=True)
    sys.stdin.readline()
""", str(lock_path_for(db))], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "ready"
        with run_lock(db) as other:
            assert other is None
        with pytest.raises(InitDbError):
            init_db(db, "live")
        with FileLock(str(db) + ".digest.lock"):
            with writing(make_session_factory(engine)) as session:
                session.add(DigestRun(status="success", started_at=1))
    finally:
        child.communicate("stop", timeout=10)
        engine.dispose()
    with FileLock(str(db) + ".digest.lock"):
        with pytest.raises(InitDbError):
            init_db(db, "live")
    assert init_db(db, "live")["schema_revision"] == "0004"
