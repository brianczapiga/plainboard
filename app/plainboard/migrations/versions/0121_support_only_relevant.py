"""Support agents (#255): only_relevant, an agent that may leave a message unanswered (status no_reply)."""

import sqlalchemy as sa
from alembic import op

revision = "0121"
down_revision = "0120"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("support_agents") as batch:
        batch.add_column(sa.Column("only_relevant", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    with op.batch_alter_table("support_agents") as batch:
        batch.drop_column("only_relevant")
