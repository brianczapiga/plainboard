"""Support agents (#253): support_agents and their questions from outside, support_requests."""

import sqlalchemy as sa
from alembic import op

revision = "0119"
down_revision = "0118"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "support_agents",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("provider", sa.String(50), nullable=False, server_default="claude_code"),
        sa.Column("model", sa.String(100), nullable=False, server_default=""),
        sa.Column("effort", sa.String(20), nullable=True),
        sa.Column("instructions", sa.Text(), nullable=False, server_default=""),
        sa.Column("notes", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("permissions", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("rate_per_minute", sa.Integer(), nullable=False, server_default="6"),
        sa.Column("rate_per_day", sa.Integer(), nullable=False, server_default="200"),
        sa.Column("webhook_url", sa.String(500), nullable=False, server_default=""),
        sa.Column("webhook_secret", sa.String(64), nullable=False),
        sa.Column("key_hash", sa.String(64), nullable=True, unique=True),
        sa.Column("key_hint", sa.String(8), nullable=False, server_default=""),
        sa.Column("key_created_at", sa.DateTime(), nullable=True),
        sa.Column("last_used_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_support_agents_project_id", "support_agents", ["project_id"])
    op.create_table(
        "support_requests",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("public_id", sa.String(40), nullable=False, unique=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("support_agent_id", sa.Integer(), sa.ForeignKey("support_agents.id", ondelete="CASCADE"), nullable=False),
        sa.Column("conversation", sa.String(200), nullable=False, server_default=""),
        sa.Column("question", sa.Text(), nullable=False),
        sa.Column("answer", sa.Text(), nullable=False, server_default=""),
        sa.Column("error", sa.String(500), nullable=False, server_default=""),
        sa.Column("status", sa.String(20), nullable=False, server_default="queued"),
        sa.Column("activity", sa.String(100), nullable=False, server_default=""),
        sa.Column("provider", sa.String(50), nullable=False, server_default=""),
        sa.Column("model", sa.String(100), nullable=False, server_default=""),
        sa.Column("session_id", sa.String(200), nullable=True),
        sa.Column("session_cost_usd", sa.Float(), nullable=False, server_default="0"),
        sa.Column("cost_usd", sa.Float(), nullable=False, server_default="0"),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_support_requests_project_id", "support_requests", ["project_id"])
    op.create_index("ix_support_requests_support_agent_id", "support_requests", ["support_agent_id"])


def downgrade() -> None:
    op.drop_table("support_requests")
    op.drop_table("support_agents")
