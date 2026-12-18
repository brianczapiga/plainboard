"""Issues (#252): issue_sources, issues, issue_comments, issue_events, attachments.issue_id/issue_comment_id,
projects.issue_settings

Revision ID: 0119
Revises: 0118
"""
import sqlalchemy as sa
from alembic import op

revision = "0119"
down_revision = "0118"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "issue_sources",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("name", sa.String(200), nullable=False, server_default=""),
        sa.Column("repo", sa.String(200), nullable=False, server_default=""),
        sa.Column("repository_id", sa.Integer(), sa.ForeignKey("repositories.id", ondelete="SET NULL"), nullable=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("secret_hash", sa.String(64), nullable=True, unique=True),
        sa.Column("secret_enc", sa.Text(), nullable=True),
        sa.Column("hint", sa.String(8), nullable=False, server_default=""),
        sa.Column("created_by", sa.String(100), nullable=False, server_default=""),
        sa.Column("last_used_at", sa.DateTime(), nullable=True),
        sa.Column("last_sync_at", sa.DateTime(), nullable=True),
        sa.Column("last_error", sa.String(500), nullable=False, server_default=""),
        sa.Column("failures", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("sync_due_at", sa.DateTime(), nullable=True),
        sa.Column("etags", sa.JSON(), nullable=True),
        sa.Column("issues_since", sa.DateTime(), nullable=True),
        sa.Column("comments_since", sa.DateTime(), nullable=True),
        sa.Column("login", sa.String(200), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_issue_sources_project_id", "issue_sources", ["project_id"])
    op.create_table(
        "issues",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source_id", sa.Integer(), sa.ForeignKey("issue_sources.id", ondelete="CASCADE"), nullable=False),
        sa.Column("external_id", sa.String(200), nullable=False),
        sa.Column("number", sa.String(50), nullable=True),
        sa.Column("title", sa.String(300), nullable=False),
        sa.Column("body", sa.Text(), nullable=False, server_default=""),
        sa.Column("state", sa.String(10), nullable=False, server_default="open"),
        sa.Column("author", sa.String(200), nullable=False, server_default=""),
        sa.Column("url", sa.String(500), nullable=False, server_default=""),
        sa.Column("labels", sa.JSON(), nullable=False),
        sa.Column("assignee", sa.String(200), nullable=False, server_default=""),
        sa.Column("comment_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("external_created_at", sa.DateTime(), nullable=True),
        sa.Column("external_updated_at", sa.DateTime(), nullable=True),
        sa.Column("seen", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("delivered_at", sa.DateTime(), nullable=True),
        sa.Column("task_id", sa.Integer(), sa.ForeignKey("tasks.id", ondelete="SET NULL"), nullable=True),
        sa.Column("task_status", sa.String(20), nullable=False, server_default=""),
        sa.Column("assigned_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("source_id", "external_id"),
    )
    op.create_index("ix_issues_project_id", "issues", ["project_id"])
    op.create_index("ix_issues_source_id", "issues", ["source_id"])
    op.create_index("ix_issues_task_id", "issues", ["task_id"])
    op.create_table(
        "issue_comments",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("issue_id", sa.Integer(), sa.ForeignKey("issues.id", ondelete="CASCADE"), nullable=False),
        sa.Column("external_id", sa.String(200), nullable=True),
        sa.Column("author", sa.String(200), nullable=False, server_default=""),
        sa.Column("body", sa.Text(), nullable=False, server_default=""),
        sa.Column("url", sa.String(500), nullable=False, server_default=""),
        sa.Column("outgoing", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("sent_at", sa.DateTime(), nullable=True),
        sa.Column("delivered_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_issue_comments_issue_id", "issue_comments", ["issue_id"])
    op.create_table(
        "issue_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source_id", sa.Integer(), sa.ForeignKey("issue_sources.id", ondelete="CASCADE"), nullable=False),
        sa.Column("issue_id", sa.Integer(), sa.ForeignKey("issues.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("data", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("done_at", sa.DateTime(), nullable=True),
        sa.Column("tries", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error", sa.String(300), nullable=False, server_default=""),
    )
    op.create_index("ix_issue_events_project_id", "issue_events", ["project_id"])
    op.create_index("ix_issue_events_source_id", "issue_events", ["source_id"])
    op.create_index("ix_issue_events_issue_id", "issue_events", ["issue_id"])
    with op.batch_alter_table("attachments") as batch:
        batch.add_column(sa.Column("issue_id", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("issue_comment_id", sa.Integer(), nullable=True))
        batch.create_foreign_key("attachments_issue_id_fkey", "issues", ["issue_id"], ["id"], ondelete="CASCADE")
        batch.create_foreign_key("attachments_issue_comment_id_fkey", "issue_comments", ["issue_comment_id"], ["id"], ondelete="SET NULL")
        batch.create_index("ix_attachments_issue_id", ["issue_id"])
    with op.batch_alter_table("projects") as batch:
        batch.add_column(sa.Column("issue_settings", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("projects") as batch:
        batch.drop_column("issue_settings")
    with op.batch_alter_table("attachments") as batch:
        batch.drop_index("ix_attachments_issue_id")
        batch.drop_constraint("attachments_issue_comment_id_fkey", type_="foreignkey")
        batch.drop_constraint("attachments_issue_id_fkey", type_="foreignkey")
        batch.drop_column("issue_comment_id")
        batch.drop_column("issue_id")
    op.drop_table("issue_events")
    op.drop_table("issue_comments")
    op.drop_table("issues")
    op.drop_table("issue_sources")
