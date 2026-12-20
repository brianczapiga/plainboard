"""Pin each Gitea issue source to its own server."""

import sqlalchemy as sa
from alembic import op

revision = "0131"
down_revision = "0130"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("issue_sources", sa.Column("server", sa.String(500), nullable=False, server_default=""))


def downgrade() -> None:
    op.drop_column("issue_sources", "server")
