"""SQLAlchemy ORM models mirroring migrations/versions/0001_initial.py."""

from __future__ import annotations

from sqlalchemy import ForeignKey, Index, Integer, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class AIEvent(Base):
    __tablename__ = "ai_event"

    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[str] = mapped_column(Text)
    dedup_key: Mapped[str] = mapped_column(Text, unique=True)
    source_url: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    summary_zh: Mapped[str | None] = mapped_column(Text)
    model_facts: Mapped[str | None] = mapped_column(Text)
    vendor: Mapped[str | None] = mapped_column(Text)
    model_name: Mapped[str | None] = mapped_column(Text)
    event_type: Mapped[str] = mapped_column(Text)
    published_at: Mapped[int | None] = mapped_column(Integer)
    first_seen_at: Mapped[int] = mapped_column(Integer)
    llm_status: Mapped[str] = mapped_column(Text)
    raw_json: Mapped[str] = mapped_column(Text)


class DigestRun(Base):
    __tablename__ = "digest_run"

    id: Mapped[int] = mapped_column(primary_key=True)
    status: Mapped[str] = mapped_column(Text)
    started_at: Mapped[int] = mapped_column(Integer)
    finished_at: Mapped[int | None] = mapped_column(Integer)
    sources_ok: Mapped[int] = mapped_column(default=0)
    sources_failed: Mapped[int] = mapped_column(default=0)
    events_new: Mapped[int] = mapped_column(default=0)
    llm_calls: Mapped[int] = mapped_column(default=0)
    llm_failed: Mapped[int] = mapped_column(default=0)
    github_requests: Mapped[int] = mapped_column(default=0)
    notes: Mapped[str] = mapped_column(Text, default="{}")


class DigestIssue(Base):
    __tablename__ = "digest_issue"
    __table_args__ = (UniqueConstraint("issue_date", "recipient"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    issue_date: Mapped[str] = mapped_column(Text)
    recipient: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    event_count: Mapped[int] = mapped_column(Integer)
    event_ids: Mapped[str] = mapped_column(Text)
    sent_at: Mapped[int | None] = mapped_column(Integer)
    attempts: Mapped[int] = mapped_column(default=0)
    body_html: Mapped[str] = mapped_column(Text)
    body_text: Mapped[str] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    run_id: Mapped[int] = mapped_column(ForeignKey("digest_run.id"))


class HnItemWork(Base):
    """待处理 HN item：先落 ID 再取详情，跌出列表后仍可从这里续跑。"""

    __tablename__ = "hn_item_work"

    item_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    sources: Mapped[str] = mapped_column(Text, nullable=False, default="")
    first_seen_at: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[int] = mapped_column(Integer, nullable=False)
    last_seen_at: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_processed_at: Mapped[int | None] = mapped_column(Integer, nullable=True)


class HnStory(Base):
    __tablename__ = "hn_story"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    text_plain: Mapped[str | None] = mapped_column(Text, nullable=True)
    url: Mapped[str | None] = mapped_column(Text, nullable=True)
    hn_url: Mapped[str] = mapped_column(Text, nullable=False)
    author: Mapped[str | None] = mapped_column(Text, nullable=True)
    score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    descendants: Mapped[int | None] = mapped_column(Integer, nullable=True)
    visible: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    posted_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    first_collected_at: Mapped[int] = mapped_column(Integer, nullable=False)
    last_collected_at: Mapped[int] = mapped_column(Integer, nullable=False)
    last_refresh_date: Mapped[str | None] = mapped_column(Text, nullable=True)


class GithubRepo(Base):
    __tablename__ = "github_repo"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    canonical_name: Mapped[str] = mapped_column(Text, nullable=False)
    display_name: Mapped[str] = mapped_column(Text, nullable=False)
    html_url: Mapped[str] = mapped_column(Text, nullable=False)
    language: Mapped[str | None] = mapped_column(Text, nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    description_zh: Mapped[str | None] = mapped_column(Text, nullable=True)
    topics: Mapped[str | None] = mapped_column(Text, nullable=True)
    latest_stars: Mapped[int | None] = mapped_column(Integer, nullable=True)
    latest_forks: Mapped[int | None] = mapped_column(Integer, nullable=True)
    first_observed_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_observed_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    available: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    next_retry_at: Mapped[int | None] = mapped_column(Integer, nullable=True)


Index("ix_github_repo_canonical_name", GithubRepo.canonical_name)


class RepoLinkCandidate(Base):
    __tablename__ = "repo_link_candidate"

    story_id: Mapped[int] = mapped_column(
        Integer, primary_key=True, nullable=False
    )
    requested_key: Mapped[str] = mapped_column(Text, primary_key=True, nullable=False)
    original_url: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="pending")
    due_at: Mapped[int] = mapped_column(Integer, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    repo_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    resolved_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_error_type: Mapped[str | None] = mapped_column(Text, nullable=True)


Index("ix_candidate_status_due", RepoLinkCandidate.status, RepoLinkCandidate.due_at)
Index("ix_candidate_key", RepoLinkCandidate.requested_key)


class StoryRepo(Base):
    __tablename__ = "story_repo"

    story_id: Mapped[int] = mapped_column(Integer, primary_key=True, nullable=False)
    repo_id: Mapped[int] = mapped_column(Integer, primary_key=True, nullable=False)
    first_seen_at: Mapped[int] = mapped_column(Integer, nullable=False)


Index("ix_story_repo_repo_story", StoryRepo.repo_id, StoryRepo.story_id)


class CollectionRun(Base):
    __tablename__ = "collection_run"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    mode: Mapped[str] = mapped_column(Text, nullable=False)
    dataset: Mapped[str] = mapped_column(Text, nullable=False)
    started_at: Mapped[int] = mapped_column(Integer, nullable=False)
    finished_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    hn_top_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    hn_new_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    discovered: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    new_stories: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    processed_items: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    failed_items: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    candidates_new: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    linked: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    snapshots: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    github_requests: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    github_deferred: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)


class RepoSnapshotDaily(Base):
    __tablename__ = "repo_snapshot_daily"

    repo_id: Mapped[int] = mapped_column(Integer, primary_key=True, nullable=False)
    observed_date: Mapped[str] = mapped_column(Text, primary_key=True, nullable=False)
    observed_at: Mapped[int] = mapped_column(Integer, nullable=False)
    stars: Mapped[int] = mapped_column(Integer, nullable=False)
    forks: Mapped[int] = mapped_column(Integer, nullable=False)
    run_id: Mapped[int] = mapped_column(Integer, nullable=False)


class CollectionError(Base):
    __tablename__ = "collection_error"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    stage: Mapped[str] = mapped_column(Text, nullable=False)
    resource: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_type: Mapped[str] = mapped_column(Text, nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    at: Mapped[int] = mapped_column(Integer, nullable=False)


Index("ix_collection_error_run", CollectionError.run_id)


class CollectorState(Base):
    __tablename__ = "collector_state"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)


class Delivery(Base):
    __tablename__ = "digest_delivery"
    issue_id: Mapped[int] = mapped_column(ForeignKey("digest_issue.id"), primary_key=True)
    address: Mapped[str] = mapped_column(Text, primary_key=True)
    role: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, default="pending", index=True)
    attempts: Mapped[int] = mapped_column(default=0)
    error: Mapped[str | None] = mapped_column(Text)
    accepted_at: Mapped[int | None]
    retry_at: Mapped[int | None]


class Subscription(Base):
    __tablename__ = "digest_subscription"
    address: Mapped[str] = mapped_column(Text, primary_key=True)
    active: Mapped[int]
    updated_at: Mapped[int]


class Checkpoint(Base):
    __tablename__ = "digest_checkpoint"
    day: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text, primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("digest_run.id"))
    payload: Mapped[str] = mapped_column(Text)
