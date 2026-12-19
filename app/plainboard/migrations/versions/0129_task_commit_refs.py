"""Store external commit references on tickets."""

import sqlalchemy as sa
from alembic import op

revision = "0129"
down_revision = "0126"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "task_commit_refs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("task_id", sa.Integer(), sa.ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False),
        sa.Column("repository", sa.String(255), nullable=False),
        sa.Column("sha", sa.String(64), nullable=False),
        sa.Column("url", sa.String(2083)),
        sa.UniqueConstraint("task_id", "repository", "sha"),
    )


def downgrade() -> None:
    op.drop_table("task_commit_refs")
