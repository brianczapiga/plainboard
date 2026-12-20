"""MCP OAuth audit entries: without a personal token, naming the connection and its client instead."""

import sqlalchemy as sa
from alembic import op

revision = "0128"
down_revision = "0127"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("mcp_calls") as batch:
        batch.alter_column("token_id", existing_type=sa.Integer(), nullable=True)
        batch.add_column(sa.Column("oauth_grant", sa.String(64)))
        batch.add_column(sa.Column("oauth_client", sa.String(64)))


def downgrade() -> None:
    op.execute("UPDATE mcp_calls SET token_id = 0 WHERE token_id IS NULL")
    with op.batch_alter_table("mcp_calls") as batch:
        batch.drop_column("oauth_client")
        batch.drop_column("oauth_grant")
        batch.alter_column("token_id", existing_type=sa.Integer(), nullable=False)
