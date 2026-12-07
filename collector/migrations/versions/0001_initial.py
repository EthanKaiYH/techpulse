"""TechPulse v0.2 initial schema.

Revision ID: 0001
Revises:
Create Date: 2026-11-30
"""

import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "hn_item_work",
        sa.Column("item_id", sa.Integer(), primary_key=True),
        # 来源标记，逗号分隔：top,new
        sa.Column("sources", sa.Text(), nullable=False),
        sa.Column("first_seen_at", sa.Integer(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),  # pending | done | failed
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_attempt_at", sa.Integer(), nullable=False),
        sa.Column("last_seen_at", sa.Integer(), nullable=False),
        sa.Column("last_processed_at", sa.Integer(), nullable=True),
    )
    op.create_index(
        "ix_hn_item_work_status_next", "hn_item_work", ["status", "next_attempt_at"]
    )

    op.create_table(
        "hn_story",
        sa.Column("id", sa.Integer(), primary_key=True),  # HN item id
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("text_plain", sa.Text(), nullable=True),
        sa.Column("url", sa.Text(), nullable=True),  # 外链
        sa.Column("hn_url", sa.Text(), nullable=False),
        sa.Column("author", sa.Text(), nullable=True),
        sa.Column("score", sa.Integer(), nullable=True),
        sa.Column("descendants", sa.Integer(), nullable=True),
        sa.Column("visible", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("posted_at", sa.Integer(), nullable=True),
        sa.Column("first_collected_at", sa.Integer(), nullable=False),
        sa.Column("last_collected_at", sa.Integer(), nullable=False),
        sa.Column("last_refresh_date", sa.Text(), nullable=True),  # UTC YYYY-MM-DD
    )
    op.create_index("ix_hn_story_visible_posted", "hn_story", ["visible", "posted_at"])

    op.create_table(
        "github_repo",
        sa.Column("id", sa.Integer(), primary_key=True),  # GitHub 数字 ID
        sa.Column("canonical_name", sa.Text(), nullable=False),  # 小写 owner/repo
        sa.Column("display_name", sa.Text(), nullable=False),
        sa.Column("html_url", sa.Text(), nullable=False),
        sa.Column("language", sa.Text(), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("topics", sa.Text(), nullable=True),  # JSON 数组
        sa.Column("latest_stars", sa.Integer(), nullable=True),
        sa.Column("latest_forks", sa.Integer(), nullable=True),
        sa.Column("first_observed_at", sa.Integer(), nullable=True),
        sa.Column("last_observed_at", sa.Integer(), nullable=True),
        sa.Column("available", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("next_retry_at", sa.Integer(), nullable=True),
    )
    op.create_index(
        "ix_github_repo_canonical_name", "github_repo", ["canonical_name"], unique=False
    )

    op.create_table(
        "repo_link_candidate",
        sa.Column("story_id", sa.Integer(), nullable=False),
        sa.Column("requested_key", sa.Text(), nullable=False),
        sa.Column("original_url", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),  # url | text
        sa.Column("status", sa.Text(), nullable=False),  # pending | linked | unavailable | failed
        sa.Column("due_at", sa.Integer(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("repo_id", sa.Integer(), nullable=True),
        sa.Column("resolved_at", sa.Integer(), nullable=True),
        sa.Column("last_error_type", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("story_id", "requested_key"),
        sa.ForeignKeyConstraint(["story_id"], ["hn_story.id"]),
        sa.ForeignKeyConstraint(["repo_id"], ["github_repo.id"]),
    )
    op.create_index(
        "ix_candidate_status_due", "repo_link_candidate", ["status", "due_at"]
    )
    op.create_index("ix_candidate_key", "repo_link_candidate", ["requested_key"])

    op.create_table(
        "story_repo",
        sa.Column("story_id", sa.Integer(), nullable=False),
        sa.Column("repo_id", sa.Integer(), nullable=False),
        sa.Column("first_seen_at", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("story_id", "repo_id"),
        sa.ForeignKeyConstraint(["story_id"], ["hn_story.id"]),
        sa.ForeignKeyConstraint(["repo_id"], ["github_repo.id"]),
    )
    op.create_index("ix_story_repo_repo_story", "story_repo", ["repo_id", "story_id"])

    op.create_table(
        "collection_run",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("status", sa.Text(), nullable=False),  # running | success | partial | failed | interrupted
        sa.Column("mode", sa.Text(), nullable=False),  # general | smoke
        sa.Column("dataset", sa.Text(), nullable=False),
        sa.Column("started_at", sa.Integer(), nullable=False),
        sa.Column("finished_at", sa.Integer(), nullable=True),
        sa.Column("hn_top_count", sa.Integer(), nullable=True),
        sa.Column("hn_new_count", sa.Integer(), nullable=True),
        sa.Column("discovered", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("new_stories", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("processed_items", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("failed_items", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("candidates_new", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("linked", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("snapshots", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("github_requests", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("github_deferred", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("notes", sa.Text(), nullable=True),
    )

    op.create_table(
        "repo_snapshot_daily",
        sa.Column("repo_id", sa.Integer(), nullable=False),
        sa.Column("observed_date", sa.Text(), nullable=False),  # UTC YYYY-MM-DD
        sa.Column("observed_at", sa.Integer(), nullable=False),
        sa.Column("stars", sa.Integer(), nullable=False),
        sa.Column("forks", sa.Integer(), nullable=False),
        sa.Column("run_id", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("repo_id", "observed_date"),
        sa.ForeignKeyConstraint(["repo_id"], ["github_repo.id"]),
        sa.ForeignKeyConstraint(["run_id"], ["collection_run.id"]),
    )

    op.create_table(
        "collection_error",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("run_id", sa.Integer(), nullable=True),
        sa.Column("source", sa.Text(), nullable=False),  # hn | github
        sa.Column("stage", sa.Text(), nullable=False),
        sa.Column("resource", sa.Text(), nullable=True),
        sa.Column("error_type", sa.Text(), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("at", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["run_id"], ["collection_run.id"]),
    )
    op.create_index("ix_collection_error_run", "collection_error", ["run_id"])

    op.create_table(
        "collector_state",
        sa.Column("key", sa.Text(), primary_key=True),
        sa.Column("value", sa.Text(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("collector_state")
    op.drop_table("collection_error")
    op.drop_table("repo_snapshot_daily")
    op.drop_table("collection_run")
    op.drop_table("story_repo")
    op.drop_table("repo_link_candidate")
    op.drop_table("github_repo")
    op.drop_table("hn_story")
    op.drop_table("hn_item_work")
