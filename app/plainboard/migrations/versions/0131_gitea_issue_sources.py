"""Gitea repositories as issue sources: the installation's base URL."""

import sqlalchemy as sa
from alembic import op

revision = "0131"
down_revision = "0130"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("issue_sources", sa.Column("base_url", sa.String(300), nullable=False, server_default=""))


def downgrade() -> None:
    op.drop_column("issue_sources", "base_url")
