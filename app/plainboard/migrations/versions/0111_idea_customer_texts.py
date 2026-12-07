"""Customer texts on ideas (#220): ideas.customer_title, customer_description, customer_texts for the public API

Revision ID: 0111
Revises: 0110
"""
import sqlalchemy as sa
from alembic import op

revision = "0111"
down_revision = "0110"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("ideas") as batch:
        batch.add_column(sa.Column("customer_title", sa.String(150), nullable=False, server_default=""))
        batch.add_column(sa.Column("customer_description", sa.Text(), nullable=False, server_default=""))
        batch.add_column(sa.Column("customer_texts", sa.JSON(), nullable=False, server_default="{}"))


def downgrade() -> None:
    with op.batch_alter_table("ideas") as batch:
        batch.drop_column("customer_texts")
        batch.drop_column("customer_description")
        batch.drop_column("customer_title")
