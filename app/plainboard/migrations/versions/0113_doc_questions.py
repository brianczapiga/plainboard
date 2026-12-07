"""Questions to a doc site's assistant (#225): doc_questions, and doc_sites.assistant_keep_days

Revision ID: 0113
Revises: 0112
"""
import sqlalchemy as sa
from alembic import op

revision = "0113"
down_revision = "0112"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "doc_questions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("site_id", sa.Integer(), sa.ForeignKey("doc_sites.id", ondelete="CASCADE"), nullable=False),
        sa.Column("release_id", sa.Integer(), sa.ForeignKey("doc_releases.id", ondelete="SET NULL"), nullable=True),
        sa.Column("release", sa.String(80), nullable=False),
        sa.Column("lang", sa.String(20), nullable=False),
        sa.Column("page", sa.String(500), nullable=False),
        sa.Column("at", sa.DateTime(), nullable=False),
        sa.Column("conversation", sa.String(32), nullable=False),
        sa.Column("visitor", sa.String(32), nullable=False),
        sa.Column("question", sa.Text(), nullable=False),
        sa.Column("answer", sa.Text(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("seconds", sa.Float(), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=False),
        sa.Column("output_tokens", sa.Integer(), nullable=False),
        sa.Column("cost_usd", sa.Float(), nullable=False),
        sa.Column("model", sa.String(100), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("vector", sa.LargeBinary(), nullable=True),
        sa.Column("vector_model", sa.String(100), nullable=False),
    )
    op.create_index("ix_doc_questions_project_id", "doc_questions", ["project_id"])
    op.create_index("ix_doc_questions_site_at", "doc_questions", ["site_id", "at"])
    with op.batch_alter_table("doc_sites") as batch:
        batch.add_column(sa.Column("assistant_keep_days", sa.Integer(), nullable=False, server_default="90"))


def downgrade() -> None:
    with op.batch_alter_table("doc_sites") as batch:
        batch.drop_column("assistant_keep_days")
    op.drop_table("doc_questions")
