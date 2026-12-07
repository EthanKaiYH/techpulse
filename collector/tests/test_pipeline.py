"""pipeline 全链路离线测试：首关联、限流重启、详情失败续跑、UTC 日观测、D+7、预算、改名。

所有 HTTP 用 MockTransport，时钟可控（clock["now"]），sleep 为空操作。
每轮 env.run() 都新建客户端——与真实进程一致（run_once 结束时关闭自己的客户端）。
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

import httpx
from filelock import FileLock

from techpulse_collector.github import GitHubClient
from techpulse_collector.hn import HnClient
from techpulse_collector.models import (
    CollectionError,
    CollectionRun,
    GithubRepo,
    HnItemWork,
    HnStory,
    RepoLinkCandidate,
    RepoSnapshotDaily,
    StoryRepo,
)
from techpulse_collector.storage import (
    get_state,
    init_db,
    lock_path_for,
    make_engine,
    make_session_factory,
    set_state,
)

DAY = 86400
# 2026-11-30 12:00:00 UTC（记作 D0）
T0 = int(datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc).timestamp())
D0 = "2026-11-30"


def utc(year, month, day, hour=12, minute=0):
    return int(datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp())


def make_hn(items: dict, top: list[int], new: list[int], fail_ids=()) -> HnClient:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/topstories.json"):
            return httpx.Response(200, json=top)
        if path.endswith("/newstories.json"):
            return httpx.Response(200, json=new)
        m = re.search(r"/item/(\d+)\.json$", path)
        if m:
            item_id = int(m.group(1))
            if item_id in fail_ids:
                return httpx.Response(500)
            data = items.get(item_id)
            if data is None:
                return httpx.Response(
                    200, content=b"null", headers={"content-type": "application/json"}
                )
            return httpx.Response(200, json=data)
        return httpx.Response(404)

    return HnClient(base_url="https://hn.test/v0", transport=httpx.MockTransport(handler))


class GhStub:
    """GitHub 路由表：key -> callable(clock)->Response 或固定 Response。"""

    def __init__(self):
        self.calls: list[str] = []
        self.routes: dict = {}
        self.clock: dict = {"now": T0}

    def ok(self, key: str, payload: dict):
        self.routes[key] = lambda clock: httpx.Response(200, json=payload)

    def raw(self, key: str, status: int, headers: dict | None = None):
        self.routes[key] = lambda clock: httpx.Response(status, headers=headers or {})

    def transport(self):
        stub = self

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            stub.calls.append(path)
            key = path[len("/repos/"):] if path.startswith("/repos/") else path
            route = stub.routes.get(key)
            if route is None:
                return httpx.Response(404)
            return route(stub.clock)

        return httpx.MockTransport(handler)


def repo_payload(repo_id=101, full_name="Foo/Bar", stars=10, forks=2, **extra):
    data = {
        "id": repo_id,
        "full_name": full_name,
        "html_url": f"https://github.com/{full_name}",
        "language": "Rust",
        "description": "desc",
        "topics": ["demo"],
        "stargazers_count": stars,
        "forks_count": forks,
        "private": False,
    }
    data.update(extra)
    return data


def story(item_id: int, **overrides) -> dict:
    base = {
        "id": item_id,
        "type": "story",
        "by": "alice",
        "time": T0 - 100,
        "title": f"Story {item_id}",
        "url": None,
        "text": None,
        "score": 10,
        "descendants": 2,
    }
    base.update(overrides)
    return base


class Env:
    """一个测试环境：独立库、可控时钟、可编程双端；每轮新建客户端。"""

    def __init__(self, make_settings, dataset="live", **settings_overrides):
        self.clock = {"now": T0}
        self.settings: Settings = make_settings(**settings_overrides)
        init_db(self.settings.db_path, dataset)
        self.engine = make_engine(self.settings.db_path)
        self.factory = make_session_factory(self.engine)
        self._hn_args: tuple = ({}, [], [])
        self._stub: GhStub = GhStub()

    def set_hn(self, items: dict, top: list[int], new: list[int], fail_ids=()) -> None:
        self._hn_args = (items, top, new, fail_ids)

    def set_gh(self, stub: GhStub) -> None:
        self._stub = stub
        self._stub.clock = self.clock

    def query_all(self, model):
        with self.factory() as s:
            objs = s.query(model).all()
            return [
                {c.name: getattr(o, c.name) for c in model.__table__.columns}
                for o in objs
            ]

    def query_one(self, model, **equal):
        rows = [r for r in self.query_all(model) if all(r[k] == v for k, v in equal.items())]
        return rows[0] if rows else None

    def run(self) -> int:
        from techpulse_collector.pipeline import run_once

        hn = make_hn(*self._hn_args)
        gh = GitHubClient(
            base_url="https://api.test",
            transport=self._stub.transport(),
            now_fn=lambda: self.clock["now"],
            sleep_fn=lambda s: None,
        )
        return run_once(
            self.settings,
            hn=hn,
            gh=gh,
            now_fn=lambda: self.clock["now"],
            sleep_fn=lambda s: None,
        )

    def state(self, key: str):
        with self.factory() as s:
            return get_state(s, key)

    def close(self):
        self.engine.dispose()


# ---------------------------------------------------------------- A1 首关联


def test_first_run_links_repos_and_dedupes(make_settings):
    items = {
        1: story(1, url="https://github.com/foo/bar/", time=T0 - 300),
        2: story(2, text='<a href="https://github.com/baz/qux.git">x</a>', time=T0 - 200),
        3: story(3, url="https://github.com/Foo/Bar?tab=readme", time=T0 - 100),
    }
    env = Env(make_settings)
    stub = GhStub()
    stub.ok("foo/bar", repo_payload())
    stub.raw("baz/qux", 404)
    env.set_hn(items, top=[1, 3], new=[1, 2, 3])
    env.set_gh(stub)
    try:
        rc = env.run()
        assert rc == 0
        run = env.query_one(CollectionRun, id=1)
        assert run["status"] == "success"
        assert run["discovered"] == 3
        assert run["processed_items"] == 3
        assert run["candidates_new"] == 3
        assert run["linked"] == 2
        assert run["snapshots"] == 1
        assert run["github_requests"] == 2  # foo/bar（合并两个故事）+ baz/qux

        works = {w["item_id"]: w for w in env.query_all(HnItemWork)}
        assert set(works) == {1, 2, 3}
        assert all(w["status"] == "done" for w in works.values())
        assert works[1]["sources"] == "new,top"
        assert works[2]["sources"] == "new"

        assert len(env.query_all(HnStory)) == 3

        cands = {(c["story_id"], c["requested_key"]): c for c in env.query_all(RepoLinkCandidate)}
        assert cands[(1, "foo/bar")]["status"] == "linked"
        assert cands[(1, "foo/bar")]["repo_id"] == 101
        assert cands[(3, "foo/bar")]["status"] == "linked"  # 同 key 复用一次请求
        assert cands[(3, "foo/bar")]["original_url"].endswith("?tab=readme")
        c404 = cands[(2, "baz/qux")]
        assert c404["status"] == "pending"  # 404：保留候选，延后复查
        assert c404["last_error_type"] == "not_found"
        assert c404["due_at"] == T0 + DAY

        repos = env.query_all(GithubRepo)
        assert len(repos) == 1
        assert repos[0]["id"] == 101
        assert repos[0]["canonical_name"] == "foo/bar"
        assert repos[0]["display_name"] == "Foo/Bar"  # 保留 API 规范名
        assert repos[0]["latest_stars"] == 10

        snaps = env.query_all(RepoSnapshotDaily)
        assert len(snaps) == 1
        assert snaps[0]["repo_id"] == 101
        assert snaps[0]["observed_date"] == D0
        assert snaps[0]["stars"] == 10
        assert snaps[0]["run_id"] == 1

        links = {(l["story_id"], l["repo_id"]) for l in env.query_all(StoryRepo)}
        assert links == {(1, 101), (3, 101)}

        # 幂等重跑：无新增、无请求（当天已有快照全部复用）
        rc2 = env.run()
        assert rc2 == 0
        run2 = env.query_one(CollectionRun, id=2)
        assert run2["status"] == "success"
        assert run2["processed_items"] == 0
        assert run2["new_stories"] == 0
        assert run2["github_requests"] == 0
        assert len(env.query_all(GithubRepo)) == 1
        assert len(env.query_all(RepoSnapshotDaily)) == 1
        assert len(env.query_all(StoryRepo)) == 2
    finally:
        env.close()


# ---------------------------------------------------------------- A2 限流与重启


def test_rate_limit_cooldown_and_restart(make_settings):
    items = {1: story(1, url="https://github.com/foo/bar")}
    env = Env(make_settings)
    env.set_hn(items, top=[1], new=[1])

    stub1 = GhStub()  # 主限流：余量 0，1 小时后重置
    stub1.routes["foo/bar"] = lambda clock: httpx.Response(
        403,
        headers={
            "x-ratelimit-remaining": "0",
            "x-ratelimit-reset": str(clock["now"] + 3600),
        },
    )
    env.set_gh(stub1)
    try:
        rc = env.run()
        assert rc == 0
        run1 = env.query_one(CollectionRun, id=1)
        assert run1["status"] == "partial"
        assert run1["github_requests"] == 1
        assert env.state("github_not_before") == str(T0 + 3600)
        assert env.query_one(RepoLinkCandidate, story_id=1)["status"] == "pending"
        assert env.query_all(GithubRepo) == []

        # 重启（新进程），时钟仍在冷却期内：GitHub 调用次数必须为 0
        stub2 = GhStub()
        stub2.raw("foo/bar", 403)
        env.set_gh(stub2)
        rc2 = env.run()
        assert rc2 == 0
        run2 = env.query_one(CollectionRun, id=2)
        assert run2["github_requests"] == 0
        assert stub2.calls == []  # 冷却期内零请求
        assert env.query_one(RepoLinkCandidate, story_id=1)["status"] == "pending"

        # 到期后重启：续跑未完成项
        env.clock["now"] = T0 + 3601
        stub3 = GhStub()
        stub3.ok("foo/bar", repo_payload())
        env.set_gh(stub3)
        rc3 = env.run()
        assert rc3 == 0
        run3 = env.query_one(CollectionRun, id=3)
        assert run3["github_requests"] == 1
        assert env.state("github_not_before") is None  # 冷却清除
        cand = env.query_one(RepoLinkCandidate, story_id=1)
        assert cand["status"] == "linked" and cand["repo_id"] == 101
        assert env.query_one(RepoSnapshotDaily, repo_id=101, observed_date=D0)["stars"] == 10
    finally:
        env.close()


# ---------------------------------------------------------------- A2b 二级限流与冷却延后


def test_secondary_rate_limit_by_body_stops_round(make_settings):
    """仅响应体明确提示二级限流的 403：按限流分类、持久化冷却、停止本轮。"""
    items = {
        1: story(1, url="https://github.com/aa/sec"),
        2: story(2, url="https://github.com/zz/ok"),
    }
    env = Env(make_settings)
    env.set_hn(items, top=[], new=[1, 2])
    stub = GhStub()
    stub.routes["aa/sec"] = lambda clock: httpx.Response(
        403,
        headers={"x-ratelimit-remaining": "42"},
        json={
            "message": "You have exceeded a secondary rate limit. "
            "Please wait a few minutes before you try again."
        },
    )
    stub.routes["zz/ok"] = lambda clock: httpx.Response(200, json=repo_payload(repo_id=202))
    env.set_gh(stub)
    try:
        rc = env.run()
        assert rc == 0
        run1 = env.query_one(CollectionRun, id=1)
        assert run1["status"] == "partial"
        assert run1["github_requests"] == 1
        assert run1["github_deferred"] == 2  # aa/sec 与 zz/ok
        # 无可靠等待头：冷却至少 60 秒并持久化
        assert env.state("github_not_before") == str(T0 + 60)
        # 停止本轮后续请求：zz/ok 未被调用
        assert stub.calls == ["/repos/aa/sec"]
        assert env.query_one(RepoLinkCandidate, story_id=2)["status"] == "pending"

        # 权限类 403 样本仍按权限分类（不进入冷却）：单独一轮验证
        env2 = Env(make_settings, name="perm check.db")
        env2.set_hn({9: story(9, url="https://github.com/perm/denied")}, top=[9], new=[9])
        stub2 = GhStub()
        stub2.raw("perm/denied", 403)
        env2.set_gh(stub2)
        try:
            rc2 = env2.run()
            assert rc2 == 0
            run_p = env2.query_one(CollectionRun, id=1)
            assert run_p["github_requests"] == 1
            assert env2.state("github_not_before") is None
            err = env2.query_one(CollectionError, error_type="forbidden")
            assert err is not None and err["run_id"] == run_p["id"]
        finally:
            env2.close()
    finally:
        env.close()


def test_cooldown_defers_due_targets_with_dedupe(make_settings):
    """冷却期续跑：0 次请求；同仓库候选按一个到期目标计；partial + cooldown_deferred。"""
    items = {
        1: story(1, url="https://github.com/aa/repo"),
        2: story(2, url="https://github.com/bb/repo"),
        3: story(3, url="https://github.com/cc/repo"),
    }
    env = Env(make_settings)
    env.set_hn(items, top=[1, 2, 3], new=[1, 2, 3])
    stub1 = GhStub()  # 主限流：1 小时后重置
    stub1.routes["aa/repo"] = lambda clock: httpx.Response(
        403,
        headers={
            "x-ratelimit-remaining": "0",
            "x-ratelimit-reset": str(clock["now"] + 3600),
        },
    )
    env.set_gh(stub1)
    try:
        rc = env.run()
        assert rc == 0
        run1 = env.query_one(CollectionRun, id=1)
        assert run1["status"] == "partial"
        assert run1["github_requests"] == 1
        assert run1["github_deferred"] == 3
        assert env.state("github_not_before") == str(T0 + 3600)

        # 仍在冷却期发起新一轮；再补一条指向同一仓库 aa/repo 的候选（去重 → 仍是 3 个目标）
        items[4] = story(4, url="https://github.com/AA/Repo")
        env.set_hn(items, top=[4], new=[1, 2, 3, 4])
        stub2 = GhStub()
        stub2.raw("aa/repo", 403)
        env.set_gh(stub2)
        rc2 = env.run()
        assert rc2 == 0
        run2 = env.query_one(CollectionRun, id=2)
        assert run2["github_requests"] == 0
        assert run2["github_deferred"] == 3  # aa/repo（3 条候选去重 1）+ bb/repo + cc/repo
        assert run2["status"] == "partial"  # 无致命失败时按延后展示
        assert stub2.calls == []  # 冷却期内零请求
        rec = env.query_one(CollectionError, run_id=2, error_type="cooldown_deferred")
        assert rec is not None
        assert rec["source"] == "github" and rec["stage"] == "defer"

        # 到期后同一 SQLite 续跑：全部成功
        env.clock["now"] = T0 + 3601
        stub3 = GhStub()
        stub3.ok("aa/repo", repo_payload(repo_id=101, full_name="aa/repo"))
        stub3.ok("bb/repo", repo_payload(repo_id=102, full_name="bb/repo"))
        stub3.ok("cc/repo", repo_payload(repo_id=202, full_name="cc/repo"))
        env.set_gh(stub3)
        rc3 = env.run()
        assert rc3 == 0
        run3 = env.query_one(CollectionRun, id=3)
        assert run3["status"] == "success"
        assert run3["github_requests"] == 3
        assert run3["github_deferred"] == 0
        assert env.state("github_not_before") is None
        cands = {(c["story_id"], c["requested_key"]): c for c in env.query_all(RepoLinkCandidate)}
        assert cands[(1, "aa/repo")]["status"] == "linked"
        assert cands[(4, "aa/repo")]["status"] == "linked"
        assert cands[(2, "bb/repo")]["status"] == "linked"
        assert cands[(3, "cc/repo")]["status"] == "linked"
    finally:
        env.close()


def test_cooldown_without_due_targets_counts_nothing(make_settings):
    """冷却期内没有到期目标：不写延后数、不写 cooldown_deferred，按实际完成判定。"""
    env = Env(make_settings)
    env.set_hn({}, top=[], new=[])
    env.set_gh(GhStub())
    with env.factory() as s:
        s.add(
            HnStory(
                id=99,
                title="future story",
                hn_url="https://news.ycombinator.com/item?id=99",
                visible=1,
                first_collected_at=T0,
                last_collected_at=T0,
            )
        )
        s.add(
            RepoLinkCandidate(
                story_id=99,
                requested_key="future/repo",
                original_url="https://github.com/future/repo",
                source="manual",
                status="pending",
                due_at=T0 + 86400,  # 尚未到期
            )
        )
        set_state(s, "github_not_before", str(T0 + 3600))
        s.commit()
    try:
        rc = env.run()
        assert rc == 0
        run = env.query_one(CollectionRun, id=1)
        assert run["status"] == "success"
        assert run["github_requests"] == 0
        assert run["github_deferred"] == 0
        assert [e for e in env.query_all(CollectionError) if e["error_type"] == "cooldown_deferred"] == []
        assert env.state("github_not_before") == str(T0 + 3600)  # 冷却保留，等下一轮到期
    finally:
        env.close()


def test_budget_deferred_recorded(make_settings):
    """本地预算耗尽：写一条 budget_deferred 受控记录，延后数按去重目标计。"""
    items = {
        1: story(1, url="https://github.com/foo/bar"),
        2: story(2, url="https://github.com/baz/qux"),
    }
    env = Env(make_settings, github_budget=1)
    env.set_hn(items, top=[], new=[1, 2])
    stub = GhStub()
    stub.ok("foo/bar", repo_payload())
    stub.ok("baz/qux", repo_payload(repo_id=202, full_name="baz/qux"))
    env.set_gh(stub)
    try:
        rc = env.run()
        assert rc == 0
        run1 = env.query_one(CollectionRun, id=1)
        assert run1["github_requests"] == 1
        assert run1["github_deferred"] == 1
        rec = env.query_one(CollectionError, run_id=1, error_type="budget_deferred")
        assert rec is not None
        assert rec["source"] == "github" and rec["stage"] == "defer"
        # 预算延后是非失败记录：延后数单独驱动 partial
        assert run1["status"] == "partial"

        rc2 = env.run()  # 下一轮预算恢复，续跑成功
        run2 = env.query_one(CollectionRun, id=2)
        assert rc2 == 0 and run2["status"] == "success"
        assert run2["github_deferred"] == 0
    finally:
        env.close()


def test_success_with_remaining_zero_as_last_target(make_settings):
    """最后一个目标完成而余量归零：保存成功结果与冷却，延后 0，无其他异常仍 success。"""
    items = {1: story(1, url="https://github.com/foo/bar")}
    env = Env(make_settings)
    env.set_hn(items, top=[1], new=[1])
    stub = GhStub()
    stub.routes["foo/bar"] = lambda clock: httpx.Response(
        200,
        json=repo_payload(),
        headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(clock["now"] + 1800)},
    )
    env.set_gh(stub)
    try:
        rc = env.run()
        assert rc == 0
        run = env.query_one(CollectionRun, id=1)
        assert run["status"] == "success"
        assert run["github_requests"] == 1
        assert run["github_deferred"] == 0
        # 成功结果与冷却记录都保留
        assert env.query_one(RepoSnapshotDaily, repo_id=101, observed_date=D0) is not None
        assert env.state("github_not_before") == str(T0 + 1800)
        # 余量归零有受控记录，但属于观察记录（不把轮次打为 partial）
        errs = [e for e in env.query_all(CollectionError) if e["run_id"] == 1]
        assert len(errs) == 1 and errs[0]["error_type"] == "rate_limited"
    finally:
        env.close()


# ---------------------------------------------------------------- A3 详情失败


def test_detail_failure_retry_after_drop_from_list(make_settings):
    items = {
        1: story(1, url="https://github.com/foo/bar"),
        2: story(2, title="later"),
    }
    env = Env(make_settings)
    env.set_hn(items, top=[], new=[1, 2], fail_ids={2})
    env.set_gh(GhStub())
    try:
        rc = env.run()
        assert rc == 0  # 单条详情失败不阻塞其他 item
        run1 = env.query_one(CollectionRun, id=1)
        assert run1["status"] == "partial"
        assert run1["failed_items"] == 1
        assert run1["processed_items"] == 1
        assert env.query_one(HnStory, id=1) is not None
        assert env.query_one(HnStory, id=2) is None
        work2 = env.query_one(HnItemWork, item_id=2)
        assert work2["attempts"] == 1
        assert work2["next_attempt_at"] == T0 + 600
        err = env.query_one(CollectionError, source="hn", stage="detail")
        assert err is not None and err["resource"] == "2"

        # 同一 UTC 日内不刷新已收录帖（last_refresh_date == today）
        items[1]["score"] = 99
        # item 2 跌出列表，但落库 ID 继续续跑
        env.set_hn(items, top=[], new=[1], fail_ids=())
        env.clock["now"] = T0 + 700
        rc2 = env.run()
        assert rc2 == 0
        run2 = env.query_one(CollectionRun, id=2)
        assert run2["processed_items"] == 1
        work2b = env.query_one(HnItemWork, item_id=2)
        assert work2b["status"] == "done"
        assert work2b["attempts"] == 0
        assert env.query_one(HnStory, id=2)["title"] == "later"
        assert env.query_one(HnStory, id=1)["score"] == 10  # 同日未刷新

        # 跨 UTC 日后刷新分数
        env.clock["now"] = utc(2026, 12, 1, 9)
        rc3 = env.run()
        assert rc3 == 0
        assert env.query_one(HnStory, id=1)["score"] == 99
        run3 = env.query_one(CollectionRun, id=3)
        # story 1 与 story 2 都在 7 天窗口内，跨 UTC 日后都触发当日刷新
        assert run3["processed_items"] == 2
    finally:
        env.close()


def test_null_nonstory_and_dead_filtered(make_settings):
    items = {
        1: None,  # null item
        2: story(2, type="job", url=None),  # 非 story
        3: story(3, dead=True, url="https://github.com/dead/repo"),
        4: story(4, deleted=True),
        5: story(5, url="https://github.com/alive/repo"),
    }
    env = Env(make_settings)
    env.set_hn(items, top=[5], new=[1, 2, 3, 4, 5])
    stub = GhStub()
    stub.ok("alive/repo", repo_payload(repo_id=55, full_name="alive/repo"))
    env.set_gh(stub)
    try:
        rc = env.run()
        assert rc == 0
        works = {w["item_id"]: w for w in env.query_all(HnItemWork)}
        assert all(w["status"] == "done" for w in works.values())
        stories = {s["id"]: s for s in env.query_all(HnStory)}
        # 新发现的 null / 非 story / dead / deleted 都不建 story 行；
        # 只有已收录帖变 dead/deleted 才会保留行并置 visible=0
        assert set(stories) == {5}
        assert stories[5]["visible"] == 1
        # dead 帖不产生候选
        assert [c["requested_key"] for c in env.query_all(RepoLinkCandidate)] == ["alive/repo"]
        assert env.query_one(GithubRepo, id=55) is not None
        assert len(env.query_all(RepoSnapshotDaily)) == 1

        # 已收录帖被标为 dead：保留行并置 visible=0，从看板口径排除
        items[5]["dead"] = True
        env.set_hn(items, top=[5], new=[1, 2, 3, 4, 5])
        env.clock["now"] = T0 + DAY
        rc2 = env.run()
        assert rc2 == 0
        assert env.query_one(HnStory, id=5)["visible"] == 0
        assert len(env.query_all(RepoLinkCandidate)) == 1  # 不新增候选
    finally:
        env.close()


# ---------------------------------------------------------------- A4 日观测与 D+7


def test_two_snapshots_across_utc_midnight(make_settings):
    """跨 UTC 日两次请求间隔 < 24h：两个自然日各一条快照。"""
    items = {1: story(1, url="https://github.com/foo/bar")}
    env = Env(make_settings)
    env.set_hn(items, top=[1], new=[1])
    stub = GhStub()
    stub.ok("foo/bar", repo_payload(stars=10))
    env.set_gh(stub)
    try:
        env.run()  # D0 12:00
        env.clock["now"] = utc(2026, 11, 30, 23, 55)  # 23:55，同日不刷新详情
        env.run()
        env.clock["now"] = utc(2026, 12, 1, 0, 5)  # +10 分钟，跨过午夜
        env.run()
        snaps = sorted(env.query_all(RepoSnapshotDaily), key=lambda r: r["observed_date"])
        assert [s["observed_date"] for s in snaps] == [D0, "2026-12-01"]
        assert snaps[1]["observed_at"] - snaps[0]["observed_at"] < DAY  # <24h 两个 UTC 日
        run3 = env.query_one(CollectionRun, id=3)
        assert run3["github_requests"] == 1
        assert run3["snapshots"] == 1
        assert run3["processed_items"] == 1  # 午夜跨日触发当日刷新
    finally:
        env.close()


def test_d_plus_7_monitoring_window(make_settings):
    """单次提及：从首次观测日 D 采样到 D+7，D+8 不再采样。"""
    items = {1: story(1, url="https://github.com/foo/bar", time=T0 - DAY)}
    env = Env(make_settings)
    env.set_hn(items, top=[1], new=[1])
    stub = GhStub()
    stub.ok("foo/bar", repo_payload(stars=100))
    env.set_gh(stub)
    try:
        env.run()  # D0：首次观测
        assert env.query_one(RepoSnapshotDaily, observed_date=D0) is not None

        env.clock["now"] = T0 + 7 * DAY  # D0+7：仍在 D..D+7 窗口
        stub.calls.clear()
        env.run()
        assert len(stub.calls) == 1
        assert env.query_one(RepoSnapshotDaily, observed_date="2026-12-07") is not None

        env.clock["now"] = T0 + 8 * DAY  # D0+8：窗口外
        stub.calls.clear()
        env.run()
        assert stub.calls == []
        assert env.query_one(RepoSnapshotDaily, observed_date="2026-12-08") is None
    finally:
        env.close()


def test_negative_growth_stored_as_observed(make_settings):
    """真实负增长按实际观测值入库（API 差值为负，由 Go 端计算）。"""
    items = {1: story(1, url="https://github.com/foo/bar")}
    env = Env(make_settings)
    env.set_hn(items, top=[1], new=[1])
    stub = GhStub()
    stub.routes["foo/bar"] = lambda clock: httpx.Response(
        200, json=repo_payload(stars=520 if clock["now"] == T0 else 500)
    )
    env.set_gh(stub)
    try:
        env.run()
        env.clock["now"] = T0 + DAY
        env.run()
        snaps = {s["observed_date"]: s for s in env.query_all(RepoSnapshotDaily)}
        assert snaps[D0]["stars"] == 520
        assert snaps["2026-12-01"]["stars"] == 500
        assert env.query_one(GithubRepo, id=101)["latest_stars"] == 500
    finally:
        env.close()


# ---------------------------------------------------------------- 预算与延后


def test_github_budget_interleaves_new_links_and_stalest_snapshots(make_settings):
    env = Env(make_settings, github_budget=4)
    stub = GhStub()
    env.set_gh(stub)
    try:
        with env.factory.begin() as session:
            for repo_id in range(4):
                name = f"old/repo-{repo_id}"
                url = f"https://github.com/{name}"
                session.add(GithubRepo(id=repo_id + 100, canonical_name=name, display_name=name,
                                       html_url=url, first_observed_at=T0 - 3 * DAY,
                                       last_observed_at=T0 - (repo_id + 1) * 3600))
                stub.ok(name, repo_payload(repo_id + 100, name))
        env.set_hn({1: story(1, url="https://github.com/zzz-team/zeta"),
                    2: story(2, url="https://github.com/zzz-team/theta")}, top=[], new=[1, 2])
        stub.ok("zzz-team/theta", repo_payload(201, "zzz-team/theta"))
        stub.ok("zzz-team/zeta", repo_payload(202, "zzz-team/zeta"))

        assert env.run() == 0
        assert stub.calls == ["/repos/zzz-team/theta", "/repos/old/repo-3",
                              "/repos/old/repo-2", "/repos/old/repo-1"]
        assert env.query_one(CollectionRun, id=1)["github_deferred"] == 2

        stub.calls.clear()
        env.clock["now"] += 3600
        assert env.run() == 0
        assert stub.calls == ["/repos/zzz-team/zeta", "/repos/old/repo-0"]
        assert env.query_one(CollectionRun, id=2)["github_deferred"] == 0
        assert len(env.query_all(RepoSnapshotDaily)) == 6
    finally:
        env.close()


def test_budget_exhaustion_defers_rest(make_settings):
    items = {
        1: story(1, url="https://github.com/foo/bar"),
        2: story(2, url="https://github.com/baz/qux"),
    }
    env = Env(make_settings, github_budget=1)
    env.set_hn(items, top=[], new=[1, 2])
    stub = GhStub()
    stub.ok("foo/bar", repo_payload())
    stub.ok("baz/qux", repo_payload(repo_id=202, full_name="baz/qux"))
    env.set_gh(stub)
    try:
        rc = env.run()
        assert rc == 0
        run1 = env.query_one(CollectionRun, id=1)
        assert run1["github_requests"] == 1
        assert run1["github_deferred"] == 1  # 按 (due_at, key) 排序：baz/qux 先行
        assert env.query_one(GithubRepo, id=202) is not None
        assert env.query_one(GithubRepo, id=101) is None
        assert env.query_one(RepoLinkCandidate, story_id=1)["status"] == "pending"

        rc2 = env.run()  # 新一轮预算恢复
        run2 = env.query_one(CollectionRun, id=2)
        assert run2["github_requests"] == 1
        assert env.query_one(GithubRepo, id=101) is not None
        assert env.query_one(RepoLinkCandidate, story_id=1)["status"] == "linked"
        assert rc2 == 0
    finally:
        env.close()


# ---------------------------------------------------------------- 改名与新 ID


def test_rename_keeps_id_new_name_gets_new_row(make_settings):
    items = {1: story(1, url="https://github.com/foo/bar")}
    env = Env(make_settings)
    env.set_hn(items, top=[1], new=[1])
    stub = GhStub()
    stub.ok("foo/bar", repo_payload(repo_id=101, full_name="Foo/Bar"))
    env.set_gh(stub)
    try:
        env.run()  # D0：id 101 foo/bar
        # 第二天：仓库改名（同一数字 ID）
        stub.ok("foo/bar", repo_payload(repo_id=101, full_name="Foo/BarRenamed", stars=11))
        env.clock["now"] = T0 + DAY
        env.run()
        repo = env.query_one(GithubRepo, id=101)
        assert repo["canonical_name"] == "foo/barrenamed"
        assert repo["display_name"] == "Foo/BarRenamed"

        # 第三天：新仓库顶替旧名（不同数字 ID）→ 单独记录
        items[5] = story(5, url="https://github.com/foo/bar", time=T0 + 2 * DAY)
        env.set_hn(items, top=[5], new=[1, 5])
        stub.ok("foo/bar", repo_payload(repo_id=202, full_name="Foo/Bar", stars=1))
        stub.ok("foo/barrenamed", repo_payload(repo_id=101, full_name="Foo/BarRenamed", stars=12))
        env.clock["now"] = T0 + 2 * DAY
        env.run()
        repos = {r["id"]: r for r in env.query_all(GithubRepo)}
        assert set(repos) == {101, 202}
        assert repos[101]["canonical_name"] == "foo/barrenamed"  # 历史身份不变
        assert repos[202]["canonical_name"] == "foo/bar"  # 同名新 ID 单独一行
        cand5 = env.query_one(RepoLinkCandidate, story_id=5)
        assert cand5["status"] == "linked" and cand5["repo_id"] == 202
        snaps = env.query_all(RepoSnapshotDaily)
        day3 = "2026-12-02"
        assert len([s for s in snaps if s["repo_id"] == 202 and s["observed_date"] == day3]) == 1
        run3 = env.query_one(CollectionRun, id=3)
        assert run3["github_requests"] == 2  # foo/bar（新 ID）+ foo/barrenamed（观测）
    finally:
        env.close()


# ---------------------------------------------------------------- A5 写互斥与遗留 running


def test_busy_lock_skips_round(make_settings, capsys):
    env = Env(make_settings)
    env.set_hn({1: story(1)}, top=[1], new=[1])
    env.set_gh(GhStub())
    try:
        with FileLock(str(lock_path_for(env.settings.db_path))):
            rc = env.run()
        assert rc == 0
        out = capsys.readouterr().out
        assert "skipped_busy" in out
        assert env.query_all(CollectionRun) == []
    finally:
        env.close()


def test_stale_running_interrupted(make_settings):
    env = Env(make_settings)
    env.set_hn({1: story(1)}, top=[1], new=[1])
    env.set_gh(GhStub())
    try:
        with env.factory() as s:
            s.add(CollectionRun(status="running", mode="general", dataset="live", started_at=1))
            s.commit()
        env.run()
        runs = {r["id"]: r for r in env.query_all(CollectionRun)}
        assert runs[1]["status"] == "interrupted"
        assert runs[1]["finished_at"] == T0
        assert runs[2]["status"] == "success"
    finally:
        env.close()


# ---------------------------------------------------------------- smoke 模式裁剪


def test_smoke_mode_takes_30_of_each_list(make_settings):
    items = {i: story(i) for i in range(1, 61)}
    env = Env(make_settings, smoke=True)
    env.set_hn(items, top=list(range(1, 101)), new=list(range(21, 61)))
    env.set_gh(GhStub())
    try:
        rc = env.run()
        assert rc == 0
        works = env.query_all(HnItemWork)
        # Top 前 30（1..30）+ New 前 30（21..50），重叠 21..30 → 合并 50 个
        assert len(works) == 50
        run = env.query_one(CollectionRun, id=1)
        assert run["mode"] == "smoke"
        assert run["hn_new_count"] == 40  # 记录接口实际返回量
        assert run["hn_top_count"] == 100
        assert run["discovered"] == 50
    finally:
        env.close()


# ---------------------------------------------------------------- New 列表缺口


def test_full_new_list_gap_detected(make_settings):
    items = {1: story(1), 2: story(2)}
    env = Env(make_settings)
    env.set_hn(items, top=[], new=[1, 2])
    env.set_gh(GhStub())
    try:
        env.run()
        # 下一轮完整 New 列表与上一轮零重叠 → 记「可能有缺口」
        env.set_hn({7: story(7), 8: story(8)}, top=[], new=[7, 8])
        env.clock["now"] = T0 + DAY
        env.run()
        run2 = env.query_one(CollectionRun, id=2)
        assert run2["notes"] is not None and "可能有缺口" in run2["notes"]
    finally:
        env.close()


# ---------------------------------------------------------------- 私有仓库


def test_private_repo_deferred(make_settings):
    items = {1: story(1, url="https://github.com/foo/bar")}
    env = Env(make_settings)
    env.set_hn(items, top=[1], new=[1])
    stub = GhStub()
    stub.ok("foo/bar", repo_payload(repo_id=303, full_name="foo/bar", private=True))
    env.set_gh(stub)
    try:
        rc = env.run()
        assert rc == 0
        run = env.query_one(CollectionRun, id=1)
        # 404/私有是「观察到的不可用」：记录错误类别但轮次仍算计划范围完成
        assert run["status"] == "success"
        assert run["github_requests"] == 1
        assert env.query_all(GithubRepo) == []
        cand = env.query_one(RepoLinkCandidate, story_id=1)
        assert cand["status"] == "pending"
        assert cand["last_error_type"] == "private"
        assert cand["due_at"] == T0 + DAY
    finally:
        env.close()
