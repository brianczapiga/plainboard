"""Support agents (#256): messages read along (support_messages), a bounded context per conversation, batching and retention."""

import sqlalchemy as sa
from alembic import op

revision = "0123"
down_revision = "0122"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("support_agents") as batch:
        batch.add_column(sa.Column("messages_per_day", sa.Integer(), nullable=False, server_default="20000"))
        batch.add_column(sa.Column("context_tokens", sa.Integer(), nullable=False, server_default="40000"))
        batch.add_column(sa.Column("idle_minutes", sa.Integer(), nullable=False, server_default="10"))
        batch.add_column(sa.Column("batch_seconds", sa.Integer(), nullable=False, server_default="5"))
        batch.add_column(sa.Column("keep_days", sa.Integer(), nullable=False, server_default="30"))
    with op.batch_alter_table("support_requests") as batch:
        batch.add_column(sa.Column("context_tokens", sa.Integer(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("reply_to", sa.String(100), nullable=False, server_default=""))
    op.create_table(
        "support_messages",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("support_agent_id", sa.Integer(), sa.ForeignKey("support_agents.id", ondelete="CASCADE"), nullable=False),
        sa.Column("conversation", sa.String(200), nullable=False, server_default=""),
        sa.Column("external_id", sa.String(100), nullable=False, server_default=""),
        sa.Column("author", sa.String(100), nullable=False, server_default=""),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("at", sa.DateTime(), nullable=False),
        sa.Column("request_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_support_messages_conversation", "support_messages", ["support_agent_id", "conversation", "id"])
    op.create_index("ix_support_messages_created", "support_messages", ["support_agent_id", "created_at"])


def downgrade() -> None:
    op.drop_table("support_messages")
    with op.batch_alter_table("support_requests") as batch:
        batch.drop_column("reply_to")
        batch.drop_column("context_tokens")
    with op.batch_alter_table("support_agents") as batch:
        for name in ("keep_days", "batch_seconds", "idle_minutes", "context_tokens", "messages_per_day"):
            batch.drop_column(name)
