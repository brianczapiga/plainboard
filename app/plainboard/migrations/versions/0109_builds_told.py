"""PlainBoard tells the manager when members wait more for builds than they work (#214)

Revision ID: 0109
Revises: 0108

When and at what share of waiting the manager was last told (flow_check.builds_due): it is told again only
when the waiting grew clearly beyond that, or after a speed-up ticket was done and the cooldown passed.
"""
from alembic import op
import sqlalchemy as sa

revision = "0109"
down_revision = "0108"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("projects") as batch:
        batch.add_column(sa.Column("builds_told_at", sa.DateTime(), nullable=True))
        batch.add_column(sa.Column("builds_told_share", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("projects") as batch:
        batch.drop_column("builds_told_share")
        batch.drop_column("builds_told_at")
