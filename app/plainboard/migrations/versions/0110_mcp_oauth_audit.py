"""Allow MCP OAuth audit entries without a personal token."""

import sqlalchemy as sa
from alembic import op

revision = "0110"
down_revision = "0109"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("mcp_calls") as batch:
        batch.alter_column("token_id", existing_type=sa.Integer(), nullable=True)


def downgrade() -> None:
    op.execute("UPDATE mcp_calls SET token_id = 0 WHERE token_id IS NULL")
    with op.batch_alter_table("mcp_calls") as batch:
        batch.alter_column("token_id", existing_type=sa.Integer(), nullable=False)
