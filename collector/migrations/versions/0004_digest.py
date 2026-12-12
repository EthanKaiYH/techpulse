"""Per-address delivery, subscriber preferences and resumable editions."""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "digest_delivery",
        sa.Column("issue_id", sa.Integer, sa.ForeignKey("digest_issue.id"), primary_key=True),
        sa.Column("address", sa.Text, primary_key=True),
        sa.Column("role", sa.Text, nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("attempts", sa.Integer, nullable=False),
        sa.Column("error", sa.Text),
        sa.Column("accepted_at", sa.Integer),
        sa.Column("retry_at", sa.Integer),
    )
    op.create_index("ix_digest_delivery_status", "digest_delivery", ["status"])
    op.create_table(
        "digest_subscription",
        sa.Column("address", sa.Text, primary_key=True),
        sa.Column("active", sa.Integer, nullable=False),
        sa.Column("updated_at", sa.Integer, nullable=False),
    )
    op.create_table(
        "digest_checkpoint",
        sa.Column("day", sa.Text, primary_key=True),
        sa.Column("name", sa.Text, primary_key=True),
        sa.Column("run_id", sa.Integer, sa.ForeignKey("digest_run.id"), nullable=False),
        sa.Column("payload", sa.Text, nullable=False),
    )


def downgrade():
    for table in ("digest_checkpoint", "digest_subscription", "digest_delivery"):
        op.drop_table(table)
