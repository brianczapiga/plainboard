"""Doc API keys with limits of their own and today's use (#194)

Revision ID: 0105
Revises: 0104
"""
import sqlalchemy as sa
from alembic import op

revision = "0105"
down_revision = "0104"
branch_labels = None
depends_on = None

COLUMNS = ("rate_limit", "meaning_limit", "daily_searches", "usage_day", "requests_today", "searches_today")


def upgrade() -> None:
    with op.batch_alter_table("doc_api_keys") as batch:
        batch.add_column(sa.Column("rate_limit", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("meaning_limit", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("daily_searches", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("usage_day", sa.String(10), nullable=False, server_default=""))
        batch.add_column(sa.Column("requests_today", sa.Integer(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("searches_today", sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    with op.batch_alter_table("doc_api_keys") as batch:
        for name in COLUMNS:
            batch.drop_column(name)
