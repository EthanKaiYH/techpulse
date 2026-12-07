"""Add independent AI digest tables."""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ai_event",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("source_id", sa.Text, nullable=False),
        sa.Column("dedup_key", sa.Text, nullable=False, unique=True),
        sa.Column("source_url", sa.Text, nullable=False),
        sa.Column("title", sa.Text, nullable=False),
        sa.Column("summary_zh", sa.Text),
        sa.Column("model_facts", sa.Text),
        sa.Column("vendor", sa.Text),
        sa.Column("model_name", sa.Text),
        sa.Column("event_type", sa.Text, nullable=False),
        sa.Column("published_at", sa.Integer),
        sa.Column("first_seen_at", sa.Integer, nullable=False),
        sa.Column("llm_status", sa.Text, nullable=False),
        sa.Column("raw_json", sa.Text, nullable=False),
    )
    op.create_index("ix_ai_event_window", "ai_event", ["published_at", "first_seen_at"])
    op.create_table(
        "digest_run",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("started_at", sa.Integer, nullable=False),
        sa.Column("finished_at", sa.Integer),
        *(sa.Column(name, sa.Integer, nullable=False, server_default="0") for name in (
            "sources_ok", "sources_failed", "events_new", "llm_calls", "llm_failed", "github_requests",
        )),
        sa.Column("notes", sa.Text, nullable=False),
    )
    op.create_table(
        "digest_issue",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("issue_date", sa.Text, nullable=False),
        sa.Column("recipient", sa.Text, nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("event_count", sa.Integer, nullable=False),
        sa.Column("event_ids", sa.Text, nullable=False),
        sa.Column("sent_at", sa.Integer),
        sa.Column("attempts", sa.Integer, nullable=False),
        sa.Column("body_html", sa.Text, nullable=False),
        sa.Column("body_text", sa.Text, nullable=False),
        sa.Column("error", sa.Text),
        sa.Column("run_id", sa.Integer, sa.ForeignKey("digest_run.id"), nullable=False),
        sa.UniqueConstraint("issue_date", "recipient"),
    )


def downgrade() -> None:
    op.drop_table("digest_issue")
    op.drop_table("digest_run")
    op.drop_table("ai_event")
