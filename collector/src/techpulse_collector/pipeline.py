"""一轮采集编排：HN 发现 → 详情/清洗 → 候选 → GitHub 关联/日观测 → 运行记录。

约束（基线 §3）：
- 待处理 ID 先落库，再取详情；HTTP、退避和 HTML 解析在写事务外完成。
- GitHub 串行限预算；限流后持久化 github_not_before 并停止本轮后续请求。
- 上轮遗留 running 的运行记录在本轮拿到锁后结为 interrupted。
"""

from __future__ import annotations

import datetime as dt
import json
import time
import traceback
from dataclasses import dataclass, field

from sqlalchemy import or_
from sqlalchemy.orm import Session

from .config import Settings
from .github import GitHubClient, RepoResult
from .hn import HnClient, HnError
from .links import RepoLink, clean_title, extract_repo_links, html_to_text
from .models import (
    CollectionError,
    CollectionRun,
    GithubRepo,
    HnItemWork,
    HnStory,
    RepoLinkCandidate,
    RepoSnapshotDaily,
    StoryRepo,
)
from .storage import (
    close_stale_running_runs,
    delete_state,
    get_state,
    get_state_json,
    make_engine,
    make_session_factory,
    run_lock,
    set_state,
    set_state_json,
    utc_date,
    utcnow_ts,
)

DAY = 86400
HN_TOP_LIMIT = 100
SMOKE_LIST_LIMIT = 30
HN_CONCURRENCY = 5
ITEM_BACKOFF_STEP = 600  # 详情失败：10 分钟起，按尝试次数递增
GITHUB_BACKOFF_STEP = 1800  # GitHub 失败：30 分钟起，按尝试次数递增
RETRY_CAP = DAY
NOT_FOUND_RECHECK = DAY
OBSERVE_WINDOW_DAYS = 7  # 近 7 日提及 + D..D+7
OBSERVATIONS_PER_CANDIDATE = 3


def _start_of_utc_day(ts: int) -> int:
    d = dt.datetime.fromtimestamp(ts, dt.timezone.utc)
    d = d.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(d.timestamp())


def _to_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


@dataclass
class Target:
    """一次 GitHub 解析目标：首次关联候选或已知仓库的日观测。"""

    key: str  # 小写 owner/repo
    kind: str  # candidate | observe
    candidates: list[RepoLinkCandidate] = field(default_factory=list)
    repo: GithubRepo | None = None


@dataclass
class Ctx:
    settings: Settings
    session: Session
    run: CollectionRun
    now: int
    hn: HnClient
    gh: GitHubClient | None
    notes: dict = field(default_factory=dict)
    error_count: int = 0
    observed_count: int = 0

    @property
    def today(self) -> str:
        return utc_date(self.now)


def _record_error(
    ctx: Ctx,
    source: str,
    stage: str,
    resource: str | None,
    error_type: str,
    message: str,
    *,
    counts: bool = True,
) -> None:
    """记录错误。counts=False 表示观察性结果（如 404/私有），不降级轮次状态。"""
    ctx.session.add(
        CollectionError(
            run_id=ctx.run.id,
            source=source,
            stage=stage,
            resource=(resource or "")[:200] or None,
            error_type=error_type,
            message=(message or "")[:500],
            at=ctx.now,
        )
    )
    if counts:
        ctx.error_count += 1
    else:
        ctx.observed_count += 1


# ---------------------------------------------------------------- HN 发现


def _discover(ctx: Ctx) -> None:
    smoke = ctx.settings.smoke
    limit = SMOKE_LIST_LIMIT if smoke else HN_TOP_LIMIT
    top_ids: list[int] | None = None
    new_ids: list[int] | None = None

    try:
        new_full = ctx.hn.list_ids("new")
        # 检查点始终存完整列表（供缺口判断）；处理范围按模式裁剪
        new_ids = new_full if not smoke else new_full[:limit]
        ctx.run.hn_new_count = len(new_full)
    except HnError as exc:
        _record_error(ctx, "hn", "discover:new", "newstories", exc.error_type, exc.message)
        ctx.notes["hn_new"] = f"失败：{exc.error_type}"

    try:
        top_full = ctx.hn.list_ids("top")
        top_ids = top_full[:limit]
        ctx.run.hn_top_count = len(top_full)
    except HnError as exc:
        _record_error(ctx, "hn", "discover:top", "topstories", exc.error_type, exc.message)
        ctx.notes["hn_top"] = f"失败：{exc.error_type}"

    if new_ids is not None:
        prev = get_state_json(ctx.session, "last_full_new_list")
        if prev and isinstance(prev.get("ids"), list):
            overlap = len(set(prev["ids"]) & set(new_ids))
            if overlap == 0 and prev["ids"]:
                ctx.notes["new_list_gap"] = "可能有缺口：与上次完整 New 列表零重叠"
        set_state_json(ctx.session, "last_full_new_list", {"at": ctx.now, "ids": new_ids})

    merged: dict[int, set[str]] = {}
    if new_ids:
        for i in new_ids:
            merged.setdefault(i, set()).add("new")
    if top_ids:
        for i in top_ids:
            merged.setdefault(i, set()).add("top")
    if ctx.settings.extra_item_id is not None:
        merged.setdefault(ctx.settings.extra_item_id, set()).add("manual")

    existing_rows = (
        ctx.session.query(HnItemWork).filter(HnItemWork.item_id.in_(merged.keys())).all()
        if merged
        else []
    )
    existing = {w.item_id: w for w in existing_rows}
    new_count = 0
    for item_id, sources in merged.items():
        row = existing.get(item_id)
        if row is None:
            ctx.session.add(
                HnItemWork(
                    item_id=item_id,
                    sources=",".join(sorted(sources)),
                    first_seen_at=ctx.now,
                    status="pending",
                    next_attempt_at=ctx.now,
                    last_seen_at=ctx.now,
                )
            )
            new_count += 1
        else:
            have = set(row.sources.split(",")) if row.sources else set()
            if not sources.issubset(have):
                row.sources = ",".join(sorted(have | sources))
            row.last_seen_at = ctx.now
    ctx.run.discovered = len(merged)
    ctx.run.new_stories = new_count
    ctx.notes["scope"] = (
        f"top={len(top_ids or [])}(返回{ctx.run.hn_top_count or 0}) "
        f"new={len(new_ids or [])}(返回{ctx.run.hn_new_count or 0}) "
        f"smoke={smoke}"
    )
    ctx.session.commit()


# ---------------------------------------------------------------- HN 详情


def _upsert_story(ctx: Ctx, item_id: int, item: dict | None) -> tuple[str, list[RepoLink]]:
    """返回 (结果类别, 待登记候选)。HTTP/解析在事务外完成后才调用本函数。"""
    session = ctx.session
    story = session.get(HnStory, item_id)

    if item is None:
        # null item：视为已消失
        if story is not None:
            story.visible = 0
            story.last_collected_at = ctx.now
        return "gone", []

    if item.get("type") != "story":
        return "skip_type", []

    dead = bool(item.get("dead", False))
    deleted = bool(item.get("deleted", False))
    hidden = dead or deleted
    title = clean_title(item.get("title")) or ""
    text_plain = html_to_text(item.get("text"))
    url = item.get("url")
    visible = 0 if hidden else 1
    links = (
        extract_repo_links(url, item.get("text"))
        if visible
        else []
    )

    if story is None:
        if hidden:
            # 新发现的 dead/deleted 帖：无历史行可标记，直接跳过
            return "skip_hidden", []
        story = HnStory(
            id=item_id,
            title=title,
            text_plain=text_plain,
            url=url,
            hn_url=f"https://news.ycombinator.com/item?id={item_id}",
            author=item.get("by"),
            score=item.get("score"),
            descendants=item.get("descendants"),
            visible=visible,
            posted_at=item.get("time"),
            first_collected_at=ctx.now,
            last_collected_at=ctx.now,
            last_refresh_date=ctx.today,
        )
        session.add(story)
    else:
        story.title = title
        story.text_plain = text_plain
        story.url = url
        story.author = item.get("by")
        story.score = item.get("score")
        story.descendants = item.get("descendants")
        story.visible = visible
        story.posted_at = item.get("time")
        story.last_collected_at = ctx.now
        story.last_refresh_date = ctx.today
    return ("ok" if visible else "invisible"), links


def _upsert_candidates(ctx: Ctx, story_id: int, links: list[RepoLink]) -> int:
    inserted = 0
    for link in links:
        exists = ctx.session.get(RepoLinkCandidate, (story_id, link.requested_key))
        if exists is None:
            ctx.session.add(
                RepoLinkCandidate(
                    story_id=story_id,
                    requested_key=link.requested_key,
                    original_url=link.original_url,
                    source=link.source,
                    status="pending",
                    due_at=ctx.now,
                )
            )
            inserted += 1
        # 已存在：沿用已有处理状态，不覆盖原链接与来源
    return inserted


def _process_details(ctx: Ctx) -> None:
    session = ctx.session
    now = ctx.now
    due_work = (
        session.query(HnItemWork)
        .filter(HnItemWork.status == "pending", HnItemWork.next_attempt_at <= now)
        .all()
    )
    # 近 7 天已收录且当天未刷新分数的帖子
    cutoff = now - OBSERVE_WINDOW_DAYS * DAY
    stale_stories = (
        session.query(HnStory)
        .filter(
            HnStory.visible == 1,
            HnStory.first_collected_at >= cutoff,
            or_(
                HnStory.last_refresh_date.is_(None),
                HnStory.last_refresh_date < ctx.today,
            ),
        )
        .all()
    )
    refresh_ids = {s.id for s in stale_stories}
    target_ids = [w.item_id for w in due_work if w.item_id not in refresh_ids]
    target_ids += sorted(refresh_ids)

    if not target_ids:
        ctx.notes["hn_details"] = "本轮无到期 item"
        return

    session.commit()
    items, errors = ctx.hn.fetch_items(
        target_ids, concurrency=ctx.settings.hn_concurrency
    )

    ok = failed = new_candidates = 0
    for item_id in target_ids:
        work = session.get(HnItemWork, item_id)
        err = errors.get(item_id)
        if err is not None:
            failed += 1
            _record_error(ctx, "hn", "detail", str(item_id), err.error_type, err.message)
            if work is not None:
                work.attempts += 1
                work.next_attempt_at = min(
                    now + ITEM_BACKOFF_STEP * work.attempts, now + RETRY_CAP
                )
            continue
        kind, links = _upsert_story(ctx, item_id, items.get(item_id))
        new_candidates += _upsert_candidates(ctx, item_id, links)
        if work is not None:
            work.status = "done"
            work.attempts = 0
            work.next_attempt_at = now
            work.last_processed_at = now
        ok += 1

    ctx.run.processed_items = ok
    ctx.run.failed_items = failed
    ctx.run.candidates_new = new_candidates
    ctx.notes["hn_details"] = f"处理 {len(target_ids)}：成功 {ok}，失败 {failed}，新候选 {new_candidates}"
    session.commit()


# ---------------------------------------------------------------- GitHub


def _monitor_scope_repo_ids(ctx: Ctx) -> set[int]:
    session = ctx.session
    now = ctx.now
    mentioned = (
        session.query(StoryRepo.repo_id)
        .join(HnStory, HnStory.id == StoryRepo.story_id)
        .filter(
            HnStory.visible == 1,
            HnStory.posted_at.isnot(None),
            HnStory.posted_at >= now - OBSERVE_WINDOW_DAYS * DAY,
        )
    )
    ids = {rid for (rid,) in mentioned.all()}
    window_start = _start_of_utc_day(now) - OBSERVE_WINDOW_DAYS * DAY
    early_tracked = session.query(GithubRepo.id).filter(
        GithubRepo.first_observed_at.isnot(None),
        GithubRepo.first_observed_at >= window_start,
    )
    ids |= {rid for (rid,) in early_tracked.all()}
    return ids


def _collect_targets(ctx: Ctx) -> list[Target]:
    session = ctx.session
    now = ctx.now

    # 已知仓库当日已确认的结果可直接复用（不花请求）：有名有快照的直接关联
    _link_known_with_snapshot(ctx)

    due_cands = (
        session.query(RepoLinkCandidate)
        .filter(RepoLinkCandidate.status == "pending", RepoLinkCandidate.due_at <= now)
        .order_by(
            RepoLinkCandidate.due_at, RepoLinkCandidate.requested_key, RepoLinkCandidate.story_id
        )
        .all()
    )
    by_key: dict[str, Target] = {}
    for cand in due_cands:
        t = by_key.get(cand.requested_key)
        if t is None:
            t = Target(key=cand.requested_key, kind="candidate")
            by_key[cand.requested_key] = t
        t.candidates.append(cand)

    # 已知仓库的日观测：监控范围内、当天还没快照、到了重试时间
    today = ctx.today
    snapshotted = {
        rid
        for (rid,) in session.query(RepoSnapshotDaily.repo_id)
        .filter(RepoSnapshotDaily.observed_date == today)
        .all()
    }
    scope_ids = _monitor_scope_repo_ids(ctx)
    scope_repos = (
        session.query(GithubRepo)
        .filter(
            GithubRepo.id.in_(scope_ids - snapshotted),
            GithubRepo.available == 1,
            or_(GithubRepo.next_retry_at.is_(None), GithubRepo.next_retry_at <= now),
        )
        .order_by(GithubRepo.last_observed_at.asc().nulls_first(), GithubRepo.canonical_name, GithubRepo.id)
        .all()
        if scope_ids - snapshotted
        else []
    )
    # 候选成功也会写当天快照，所以同 key 的 observe 目标去重掉
    observations = [
        Target(key=repo.canonical_name, kind="observe", repo=repo)
        for repo in scope_repos if repo.canonical_name not in by_key
    ]
    targets = []
    observation_offset = 0
    # 两类任务都有积压时交错处理。一类处理完后，另一类可使用余下预算。
    for candidate in by_key.values():
        targets.append(candidate)
        batch_end = observation_offset + OBSERVATIONS_PER_CANDIDATE
        targets.extend(observations[observation_offset:batch_end])
        observation_offset = batch_end
    targets.extend(observations[observation_offset:])
    ctx.notes["github_targets"] = f"目标 {len(targets)} 个"
    return targets


def _link_known_with_snapshot(ctx: Ctx) -> int:
    """候选指向的仓库当天已有快照时，直接复用结果关联，不花 GitHub 请求。"""
    session = ctx.session
    today = ctx.today
    linked = 0
    pending = session.query(RepoLinkCandidate).filter(RepoLinkCandidate.status == "pending").all()
    repo_by_key = {
        r.canonical_name: r
        for r in session.query(GithubRepo).filter(GithubRepo.available == 1).all()
    }
    for cand in pending:
        repo = repo_by_key.get(cand.requested_key)
        if repo is None:
            continue
        snap = session.get(RepoSnapshotDaily, (repo.id, today))
        if snap is None:
            continue
        cand.status = "linked"
        cand.repo_id = repo.id
        cand.resolved_at = ctx.now
        link = session.get(StoryRepo, (cand.story_id, repo.id))
        if link is None:
            session.add(StoryRepo(story_id=cand.story_id, repo_id=repo.id, first_seen_at=ctx.now))
        linked += 1
    if linked:
        ctx.run.linked += linked
        ctx.session.commit()
    return linked


def _apply_success(ctx: Ctx, target: Target, data: dict) -> None:
    """成功：事务内 upsert 仓库、写当天首快照、关联候选。"""
    session = ctx.session
    now = ctx.now
    if data.get("private") is True or data.get("visibility") == "private":
        for cand in target.candidates:
            cand.attempts += 1
            cand.due_at = now + NOT_FOUND_RECHECK
            cand.last_error_type = "private"
        _record_error(ctx, "github", "resolve", target.key, "private", "仓库非公开，已延后复查", counts=False)
        return

    repo_id = data.get("id")
    if repo_id is None:
        for cand in target.candidates:
            cand.attempts += 1
            cand.due_at = min(ctx.now + GITHUB_BACKOFF_STEP * cand.attempts, ctx.now + RETRY_CAP)
            cand.last_error_type = "parse"
        _record_error(ctx, "github", "resolve", target.key, "parse", "响应缺少数字 id")
        return
    repo_id = int(repo_id)
    full_name = str(data.get("full_name") or target.key)
    canonical = full_name.lower()
    stars = _to_int(data.get("stargazers_count"), 0)
    forks = _to_int(data.get("forks_count"), 0)

    repo = session.get(GithubRepo, repo_id)
    if repo is None:
        repo = GithubRepo(
            id=repo_id,
            canonical_name=canonical,
            display_name=full_name,
            html_url=str(data.get("html_url") or f"https://github.com/{full_name}"),
            language=data.get("language"),
            description=data.get("description"),
            topics=None
            if data.get("topics") is None
            else json.dumps(data.get("topics"), ensure_ascii=False),
        )
        session.add(repo)
    else:
        # 改名：同一历史身份（数字 ID），更新展示名与规范名
        repo.canonical_name = canonical
        repo.display_name = full_name
        repo.html_url = str(data.get("html_url") or repo.html_url)
        repo.language = data.get("language")
        repo.description = data.get("description")
        repo.topics = (
            None
            if data.get("topics") is None
            else json.dumps(data.get("topics"), ensure_ascii=False)
        )
    repo.available = 1
    repo.next_retry_at = None
    repo.latest_stars = stars
    repo.latest_forks = forks
    repo.last_observed_at = now
    if repo.first_observed_at is None:
        repo.first_observed_at = now
    session.flush()

    snap = session.get(RepoSnapshotDaily, (repo.id, ctx.today))
    if snap is None:
        session.add(
            RepoSnapshotDaily(
                repo_id=repo.id,
                observed_date=ctx.today,
                observed_at=now,
                stars=stars,
                forks=forks,
                run_id=ctx.run.id,
            )
        )
        ctx.run.snapshots += 1
    # 当天已有快照：保留第一次实际取得的值，不覆盖

    for cand in target.candidates:
        cand.status = "linked"
        cand.repo_id = repo.id
        cand.resolved_at = now
        link = session.get(StoryRepo, (cand.story_id, repo.id))
        if link is None:
            session.add(
                StoryRepo(story_id=cand.story_id, repo_id=repo.id, first_seen_at=now)
            )
        ctx.run.linked += 1
    # 同 key 的 observe 目标：快照已覆盖
    session.commit()


def _apply_failure(ctx: Ctx, target: Target, result: RepoResult, backoff_step: int) -> None:
    err_type = result.error_type or result.outcome
    if target.candidates:
        for cand in target.candidates:
            cand.attempts += 1
            cand.due_at = min(
                ctx.now + backoff_step * cand.attempts, ctx.now + RETRY_CAP
            )
            cand.last_error_type = err_type
    if target.repo is not None:
        target.repo.available = 0
        target.repo.next_retry_at = ctx.now + NOT_FOUND_RECHECK
    _record_error(
        ctx, "github", "resolve" if target.kind == "candidate" else "observe",
        target.key, err_type, result.message or result.outcome,
    )


def _github_phase(ctx: Ctx) -> None:
    session = ctx.session
    now = ctx.now
    client = ctx.gh
    if client is None:
        return

    not_before_raw = get_state(session, "github_not_before")
    if not_before_raw:
        try:
            not_before = int(not_before_raw)
        except ValueError:
            not_before = 0
        if now < not_before:
            # 冷却期内不发请求，但仍按实际到期情况统计延后：
            # _collect_targets 会先做本地复用关联（不花请求），返回的即
            # 本轮需要实际发送 GitHub 请求的去重到期目标。
            targets = _collect_targets(ctx)
            deferred = len(targets)
            if deferred:
                ctx.run.github_deferred = deferred
                _record_error(
                    ctx, "github", "defer", None, "cooldown_deferred",
                    f"进入本轮时处于 GitHub 冷却期，{deferred} 个到期目标延后至冷却结束",
                    counts=False,
                )
                ctx.notes["github"] = (
                    f"冷却期内（github_not_before={not_before}），"
                    f"延后 {deferred} 个到期目标，本轮 0 次 GitHub 请求"
                )
            else:
                ctx.notes["github"] = (
                    f"冷却期内（github_not_before={not_before}），本轮无到期目标"
                )
            session.commit()
            return
        delete_state(session, "github_not_before")
        ctx.notes["github"] = f"冷却已到期（{not_before}），续跑未完成项"

    client.budget = ctx.settings.github_budget
    client.requests_used = 0
    client.rate_limited_until = None

    targets = _collect_targets(ctx)
    deferred_rest = 0
    budget_deferred = 0  # 因本地预算延后的目标数（用于写受控记录）
    for idx, target in enumerate(targets):
        remaining = client.remaining_budget
        if remaining is not None and remaining <= 0:
            deferred_rest = len(targets) - idx
            budget_deferred = deferred_rest
            ctx.notes["github_budget"] = f"预算耗尽，延后 {deferred_rest} 项"
            break
        # Release writes from previous failures before waiting on GitHub.
        session.commit()
        result = client.get_repo(target.key)
        ctx.run.github_requests = client.requests_used
        if result.outcome == "ok":
            _apply_success(ctx, target, result.data or {})
            if client.rate_limited_until is not None:
                # 成功响应余量归零：持久化冷却并停止本轮后续 GitHub 请求。
                # 该次成功结果已保存；本轮状态按实际剩余目标与其他异常判定，
                # 余量归零本身只作观察记录，不算失败。
                _persist_cooldown(ctx, client)
                deferred_rest = len(targets) - idx - 1
                _record_error(
                    ctx, "github", "resolve", target.key, "rate_limited",
                    f"成功响应余量归零，冷却至 {client.rate_limited_until}",
                    counts=False,
                )
                ctx.notes["github_ratelimit"] = (
                    f"余量归零，冷却至 {client.rate_limited_until}，延后 {deferred_rest} 项"
                )
                break
            continue
        if result.outcome == "rate_limited":
            _persist_cooldown(ctx, client, result.until)
            deferred_rest = len(targets) - idx  # 当前项与后续项全部延后
            _record_error(
                ctx, "github", "resolve", target.key, "rate_limited",
                f"限流，冷却至 {result.until}",
            )
            ctx.notes["github_ratelimit"] = (
                f"限流，冷却至 {result.until}，延后 {deferred_rest} 项"
            )
            break
        if result.outcome == "deferred":
            deferred_rest = len(targets) - idx
            budget_deferred = deferred_rest
            ctx.notes["github_budget"] = f"预算不足，延后 {deferred_rest} 项"
            break
        if result.outcome == "not_found":
            # 404：当前不可用，设置复查时间避免每轮重复请求
            for cand in target.candidates:
                cand.attempts += 1
                cand.due_at = now + NOT_FOUND_RECHECK
                cand.last_error_type = "not_found"
            if target.repo is not None:
                target.repo.available = 0
                target.repo.next_retry_at = now + NOT_FOUND_RECHECK
            _record_error(ctx, "github", "resolve", target.key, "not_found", "404：仓库当前不可用", counts=False)
            continue
        # forbidden / unavailable / error：退避后重试
        _apply_failure(ctx, target, result, GITHUB_BACKOFF_STEP)

    if budget_deferred:
        _record_error(
            ctx, "github", "defer", None, "budget_deferred",
            f"本地 GitHub 请求预算耗尽，{budget_deferred} 个目标延后至下一轮",
            counts=False,
        )
    if deferred_rest:
        ctx.run.github_deferred = deferred_rest
    session.commit()


def _persist_cooldown(ctx: Ctx, client: GitHubClient, until: int | None = None) -> None:
    value = until or client.rate_limited_until
    if value is None:
        return
    session = ctx.session
    existing = get_state(session, "github_not_before")
    if existing:
        try:
            value = max(int(existing), int(value))
        except ValueError:
            pass
    set_state(session, "github_not_before", str(int(value)))
    session.commit()


def _translate_phase(ctx: Ctx) -> None:
    """简介中文翻译：未配置 key 时跳过；任何失败只记 notes，不影响轮次状态。"""
    s = ctx.settings
    if not s.llm_api_key:
        return
    try:
        from .translator import LLMClient, translate_phase

        llm = LLMClient(s.llm_api_key, s.llm_base_url, s.llm_model)
    except Exception as exc:  # noqa: BLE001 翻译器初始化失败不影响采集
        ctx.notes["translate"] = f"LLM 初始化失败：{type(exc).__name__}: {exc}"
        return
    try:
        stats = translate_phase(ctx.session, llm, s.llm_budget)
        ctx.notes["translate"] = (
            f"待译 {stats['pending']}，翻译 {stats['translated']}，"
            f"失败 {stats['failed']}，预算外剩余 {stats['remaining']}"
        )
    except Exception as exc:  # noqa: BLE001
        ctx.notes["translate"] = f"翻译阶段异常：{type(exc).__name__}: {exc}"


# ---------------------------------------------------------------- 入口


def _finalize(ctx: Ctx) -> None:
    ctx.run.finished_at = utcnow_ts()
    if (
        ctx.run.discovered == 0
        and ctx.run.processed_items == 0
        and ctx.run.snapshots == 0
        and ctx.run.linked == 0
        and ctx.run.github_requests == 0
        and ctx.error_count > 0
    ):
        ctx.run.status = "failed"
    elif ctx.error_count > 0 or ctx.run.github_deferred > 0 or ctx.run.failed_items > 0:
        ctx.run.status = "partial"
    else:
        ctx.run.status = "success"
    ctx.run.notes = str(ctx.notes) if ctx.notes else None
    ctx.session.commit()
    print(
        f"run {ctx.run.id} {ctx.run.status}: "
        f"发现 {ctx.run.discovered}（新 {ctx.run.new_stories}）"
        f" 详情 {ctx.run.processed_items}（失败 {ctx.run.failed_items}）"
        f" 新候选 {ctx.run.candidates_new}"
        f" 关联 {ctx.run.linked} 快照 {ctx.run.snapshots}"
        f" GitHub请求 {ctx.run.github_requests} 延后 {ctx.run.github_deferred}"
    )


def run_once(
    settings: Settings,
    *,
    hn: HnClient | None = None,
    gh: GitHubClient | None = None,
    now_fn=utcnow_ts,
    sleep_fn=time.sleep,
) -> int:
    now = int(now_fn())
    with run_lock(settings.db_path) as lock:
        if lock is None:
            print("skipped_busy：同一数据库已有写进程持有锁，本轮未执行")
            return 0
        hn_client = hn or HnClient()
        gh_client = gh or GitHubClient(
            token=settings.github_token, budget=settings.github_budget
        )
        engine = make_engine(settings.db_path)
        try:
            factory = make_session_factory(engine)
            with factory() as session:
                close_stale_running_runs(session, now)
                dataset = get_state(session, "dataset") or "live"
                run = CollectionRun(
                    status="running",
                    mode="smoke" if settings.smoke else "general",
                    dataset=dataset,
                    started_at=now,
                )
                session.add(run)
                session.commit()
                ctx = Ctx(
                    settings=settings,
                    session=session,
                    run=run,
                    now=now,
                    hn=hn_client,
                    gh=gh_client,
                )
                try:
                    _discover(ctx)
                    _process_details(ctx)
                    _github_phase(ctx)
                    session.commit()
                    _translate_phase(ctx)
                    _finalize(ctx)
                    return 0 if ctx.run.status != "failed" else 1
                except Exception as exc:  # noqa: BLE001 致命错误整轮 failed
                    traceback.print_exc()
                    run.status = "failed"
                    run.finished_at = utcnow_ts()
                    run.notes = f"fatal: {type(exc).__name__}: {exc}"[:500]
                    session.commit()
                    return 1
        finally:
            engine.dispose()
            hn_client.close()
            gh_client.close()
