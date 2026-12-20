"""Keep pending maintainer attention separate from opening an issue."""

import sqlalchemy as sa
from alembic import op

revision = "0130"
down_revision = "0129"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("issues", sa.Column("attention_since", sa.DateTime()))
    # Preserve the existing badge on upgrade without resurfacing the entire history.
    op.execute("UPDATE issues SET attention_since = COALESCE(external_created_at, created_at) WHERE state = 'open' AND NOT seen AND task_id IS NULL")


def downgrade() -> None:
    op.drop_column("issues", "attention_since")
