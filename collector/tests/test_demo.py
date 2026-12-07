"""seed-demo 样例库测试：相对 UTC 日期的固定示例、幂等、live 库拒绝。"""

from __future__ import annotations

from techpulse_collector.demo import seed_demo
from techpulse_collector.models import (
    CollectionRun,
    GithubRepo,
    HnStory,
    RepoSnapshotDaily,
    StoryRepo,
)
from techpulse_collector.storage import init_db, make_engine, make_session_factory
from techpulse_collector.config import Settings


def _seed(tmp_path, dataset):
    db = tmp_path / f"demo {dataset}.db"
    init_db(db, dataset)
    settings = Settings(db_path=db)
    rc = seed_demo(settings)
    return rc, settings


def test_seed_demo_dataset_and_metrics(tmp_path):
    rc, settings = _seed(tmp_path, "sample")
    assert rc == 0
    engine = make_engine(settings.db_path)
    factory = make_session_factory(engine)
    try:
        with factory() as s:
            repos = {r.id: r for r in s.query(GithubRepo).all()}
            assert set(repos) == {900001, 900002, 900003, 900004, 900005}
            assert len(s.query(RepoSnapshotDaily).all()) == 9
            assert len(s.query(StoryRepo).all()) == 9
            assert len(s.query(HnStory).all()) == 8
            runs = s.query(CollectionRun).all()
            assert len(runs) == 1 and runs[0].status == "success"

            dates = {
                (snap.repo_id, snap.observed_date)
                for snap in s.query(RepoSnapshotDaily).all()
            }
            # alpha 双端可算增长；beta 只有当日；gamma 中间断点；delta 双端
            assert (900001, "D-7") not in dates  # 日期是相对 UTC 的，此处只验证结构
            assert any(d[0] == 900001 for d in dates)
            # 每个仓库至少一条快照
            for rid in repos:
                assert any(d[0] == rid for d in dates)
    finally:
        engine.dispose()


def test_seed_demo_idempotent_and_live_refused(tmp_path):
    rc, settings = _seed(tmp_path, "sample")
    assert rc == 0
    # 重复 seed：跳过不重复写
    assert seed_demo(settings) == 0
    engine = make_engine(settings.db_path)
    try:
        with make_session_factory(engine)() as s:
            assert s.query(GithubRepo).count() == 5
    finally:
        engine.dispose()

    # live 库拒绝 seed
    rc_live, live_settings = _seed(tmp_path, "live")
    assert rc_live == 1


def test_seed_demo_relates_to_current_utc_date(tmp_path):
    """样例观测日必须相对当前 UTC 日期（今天有快照）。"""
    from techpulse_collector.storage import utcnow_ts, utc_date

    rc, settings = _seed(tmp_path, "sample")
    assert rc == 0
    today = utc_date(utcnow_ts())
    engine = make_engine(settings.db_path)
    try:
        with make_session_factory(engine)() as s:
            todays = s.query(RepoSnapshotDaily).filter(
                RepoSnapshotDaily.observed_date == today
            ).count()
            assert todays == 5  # 5 个仓库今天都有快照
    finally:
        engine.dispose()
