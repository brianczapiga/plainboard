"""A doc site's check of visitors' questions (#226): doc_sites.assistant_check*, doc_questions.category, check_error

Revision ID: 0114
Revises: 0113
"""
import sqlalchemy as sa
from alembic import op

revision = "0114"
down_revision = "0113"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("doc_sites") as batch:
        batch.add_column(sa.Column("assistant_check", sa.String(20), nullable=False, server_default=""))
        batch.add_column(sa.Column("assistant_check_model", sa.String(100), nullable=False, server_default=""))
        batch.add_column(sa.Column("assistant_check_threshold", sa.Float(), nullable=False, server_default="0.7"))
        batch.add_column(sa.Column("assistant_check_fail_open", sa.Boolean(), nullable=False, server_default=sa.false()))
        batch.add_column(sa.Column("assistant_check_key_enc", sa.Text(), nullable=True))
    with op.batch_alter_table("doc_questions") as batch:
        batch.add_column(sa.Column("category", sa.String(40), nullable=False, server_default=""))
        batch.add_column(sa.Column("check_error", sa.String(300), nullable=False, server_default=""))


def downgrade() -> None:
    with op.batch_alter_table("doc_questions") as batch:
        batch.drop_column("check_error")
        batch.drop_column("category")
    with op.batch_alter_table("doc_sites") as batch:
        for name in ("assistant_check_key_enc", "assistant_check_fail_open", "assistant_check_threshold", "assistant_check_model", "assistant_check"):
            batch.drop_column(name)
