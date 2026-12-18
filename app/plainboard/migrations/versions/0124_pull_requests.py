"""Pull requests (#258): a GitHub source may read them too (off by default); an issue row is an issue or a pull
request, the latter with its branch, merge and check state."""

import sqlalchemy as sa
from alembic import op

revision = "0124"
down_revision = "0123"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("issue_sources") as batch:
        batch.add_column(sa.Column("pulls", sa.Boolean(), nullable=False, server_default=sa.false()))
    with op.batch_alter_table("issues") as batch:
        batch.add_column(sa.Column("kind", sa.String(10), nullable=False, server_default="issue"))
        batch.add_column(sa.Column("pull", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("issues") as batch:
        batch.drop_column("pull")
        batch.drop_column("kind")
    with op.batch_alter_table("issue_sources") as batch:
        batch.drop_column("pulls")
