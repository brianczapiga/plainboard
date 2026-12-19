"""Issue sources check now and then which of their open issues were deleted on GitHub, and remember the issues a
person removed from PlainBoard (so the next read does not bring them back while unchanged)."""

import sqlalchemy as sa
from alembic import op

revision = "0126"
down_revision = "0125"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("issue_sources") as batch:
        batch.add_column(sa.Column("gone_checked_at", sa.DateTime(), nullable=True))
        batch.add_column(sa.Column("removed", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("issue_sources") as batch:
        batch.drop_column("removed")
        batch.drop_column("gone_checked_at")
