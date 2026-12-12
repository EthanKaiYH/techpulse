"""向 sample 样例库写入相对当前 UTC 日期的固定示例数据。

演示点：
- alpha：D-7 与 D 都有快照 → 7 日增长可计算（+120）
- beta ：只有 D 快照 → 增长缺端，API 返回 null
- gamma：D-7 / D-3 / D 有快照 → 增长可计算，趋势中间有断点
- delta：D-7 520 → D 500 → 真实负增长 -20
- epsilon：首次观测日 D，验证 D+7 采样窗口
- 910006：20 天前提及 alpha → 不计入 7 日提及
- 910007：dead 帖子提及 alpha → 从看板口径排除
- 910008：Ask HN 样式（无外链、score 缺失）→ 缺测字段展示
"""

from __future__ import annotations

import datetime as dt
import sys

from .config import Settings
from .models import (
    CollectionRun,
    GithubRepo,
    HnStory,
    RepoLinkCandidate,
    RepoSnapshotDaily,
    StoryRepo,
)
from .storage import (
    get_state,
    make_engine,
    make_session_factory,
    maintenance_lock,
    utc_date,
    utcnow_ts,
)

DAY = 86400


def _ts(now: int, day_offset: int, hour: int = 2) -> int:
    d = dt.datetime.fromtimestamp(now, dt.timezone.utc)
    base = d.replace(hour=hour, minute=0, second=0, microsecond=0)
    return int(base.timestamp()) + day_offset * DAY


def seed_demo(settings: Settings) -> int:
    now = utcnow_ts()
    with maintenance_lock(settings.db_path) as lock:
        if lock is None:
            print("skipped_busy：同一数据库已有写进程持有锁，未写入样例")
            return 0
        engine = make_engine(settings.db_path)
        try:
            factory = make_session_factory(engine)
            with factory() as session:
                if get_state(session, "dataset") != "sample":
                    print(
                        "seed-demo 需要 sample 库：请先 init-db --dataset sample",
                        file=sys.stderr,
                    )
                    return 1
                if session.query(GithubRepo).first() is not None:
                    print("样例库已有数据，跳过重复写入")
                    return 0

                def story(sid: int, title: str, *, posted: int, url: str | None,
                          text_plain: str | None, score: int | None = 10,
                          visible: int = 1) -> HnStory:
                    return HnStory(
                        id=sid,
                        title=title,
                        text_plain=text_plain,
                        url=url,
                        hn_url=f"https://news.ycombinator.com/item?id={sid}",
                        author="demo-user",
                        score=score,
                        descendants=3,
                        visible=visible,
                        posted_at=posted,
                        first_collected_at=posted,
                        last_collected_at=now,
                        last_refresh_date=utc_date(now),
                    )

                stories = [
                    story(910001, "Show HN: Alpha，一个示例项目", posted=_ts(now, -1, 9),
                          url="https://github.com/sample/alpha", text_plain=None, score=42),
                    story(910002, "对比 Alpha 与 Beta 的 benchmarks", posted=_ts(now, -2, 15),
                          url=None,
                          text_plain="Compare <a href=\"https://github.com/sample/alpha\">alpha</a> "
                                     "and <a href=\"https://github.com/sample/beta\">beta</a>.",
                          score=17),
                    story(910003, "Gamma 发布 1.0", posted=_ts(now, 0, 1),
                          url="https://github.com/sample/gamma", text_plain=None, score=88),
                    story(910004, "Delta 下降的原因分析", posted=_ts(now, -3, 12),
                          url="https://github.com/sample/delta", text_plain=None, score=25),
                    story(910005, "Show HN: Epsilon 刚刚发布", posted=_ts(now, 0, 6),
                          url="https://github.com/sample/epsilon", text_plain=None, score=5),
                    story(910006, "三周前：Alpha 早期讨论（不应计入 7 日提及）",
                          posted=_ts(now, -20, 8),
                          url="https://github.com/sample/alpha", text_plain=None, score=9),
                    story(910007, "[dead] Alpha 的重复帖", posted=_ts(now, -1, 20),
                          url="https://github.com/sample/alpha", text_plain=None,
                          score=1, visible=0),
                    story(910008, "Ask HN: 如何给 Beta 写文档", posted=_ts(now, -4, 18),
                          url=None,
                          text_plain="How to document <a href=\"https://github.com/sample/beta\">beta</a>?",
                          score=None),
                ]
                session.add_all(stories)

                def repo(rid: int, name: str, lang: str, desc: str, stars: int,
                         forks: int, first_at: int, last_at: int) -> GithubRepo:
                    return GithubRepo(
                        id=rid, canonical_name=name, display_name=name,
                        html_url=f"https://github.com/{name}", language=lang,
                        description=desc, topics='["demo"]',
                        latest_stars=stars, latest_forks=forks,
                        first_observed_at=first_at, last_observed_at=last_at,
                        available=1, next_retry_at=None,
                    )

                d0 = _ts(now, 0, 3)
                repos = [
                    repo(900001, "sample/alpha", "Rust", "示例：稳定增长", 1320, 210,
                         _ts(now, -7, 2), d0),
                    repo(900002, "sample/beta", "Go", "示例：只有当天观测", 340, 30,
                         d0, d0),
                    repo(900003, "sample/gamma", "TypeScript", "示例：趋势中间缺测", 610, 55,
                         _ts(now, -7, 2), d0),
                    repo(900004, "sample/delta", "Python", "示例：真实负增长", 500, 90,
                         _ts(now, -7, 2), d0),
                    repo(900005, "sample/epsilon", "Zig", "示例：首次观测日 D", 12, 2,
                         d0, d0),
                ]
                session.add_all(repos)

                demo_run = CollectionRun(
                    status="success", mode="general", dataset="sample",
                    started_at=now - 120, finished_at=now,
                    hn_top_count=100, hn_new_count=500, discovered=8,
                    new_stories=8, processed_items=8, failed_items=0,
                    candidates_new=9, linked=9, snapshots=9,
                    github_requests=5, github_deferred=0,
                    notes="seed-demo 固定示例",
                )
                session.add(demo_run)
                session.flush()  # 拿到自增 run_id 供快照外键引用

                def snap(rid: int, day_offset: int, stars: int, forks: int) -> RepoSnapshotDaily:
                    at = _ts(now, day_offset, 2)
                    return RepoSnapshotDaily(
                        repo_id=rid, observed_date=utc_date(at), observed_at=at,
                        stars=stars, forks=forks, run_id=demo_run.id,
                    )

                session.add_all(
                    [
                        snap(900001, -7, 1200, 200), snap(900001, 0, 1320, 210),
                        snap(900002, 0, 340, 30),
                        snap(900003, -7, 500, 50), snap(900003, -3, 560, 52),
                        snap(900003, 0, 610, 55),
                        snap(900004, -7, 520, 88), snap(900004, 0, 500, 90),
                        snap(900005, 0, 12, 2),
                    ]
                )

                def srepo(sid: int, rid: int) -> StoryRepo:
                    return StoryRepo(story_id=sid, repo_id=rid, first_seen_at=now)

                session.add_all(
                    [
                        srepo(910001, 900001), srepo(910002, 900001),
                        srepo(910002, 900002), srepo(910003, 900003),
                        srepo(910004, 900004), srepo(910005, 900005),
                        srepo(910006, 900001), srepo(910007, 900001),
                        srepo(910008, 900002),
                    ]
                )

                # 一个尚未关联的候选：演示候选表驱动
                session.add(
                    RepoLinkCandidate(
                        story_id=910003,
                        requested_key="sample/zeta",
                        original_url="https://github.com/sample/zeta",
                        source="text",
                        status="pending",
                        due_at=now + DAY,
                    )
                )

                session.commit()
            print(
                "seed-demo 完成：8 条故事、5 个仓库、9 条日快照（相对 UTC "
                f"{utc_date(now)}）"
            )
            return 0
        finally:
            engine.dispose()
