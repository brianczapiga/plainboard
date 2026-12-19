"""Issue sources (#257): an own GitHub token per source (encrypted), for reading, replying and assigning."""

import sqlalchemy as sa
from alembic import op

revision = "0122"
down_revision = "0121"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("issue_sources") as batch:
        batch.add_column(sa.Column("token_enc", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("issue_sources") as batch:
        batch.drop_column("token_enc")
