"""Actions (#213): saved scripts people start with one click, their chains and runs

Revision ID: 0108
Revises: 0107
"""
import sqlalchemy as sa
from alembic import op

revision = "0108"
down_revision = "0106"  # TEMP: 0107 before push
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "actions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("agent_id", sa.Integer(), sa.ForeignKey("agents.id", ondelete="SET NULL"), nullable=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("command", sa.Text(), nullable=False),
        sa.Column("repository", sa.String(100), nullable=False),
        sa.Column("options", sa.JSON(), nullable=False),
        sa.Column("changes", sa.JSON(), nullable=False),
        sa.Column("created_by_agent_id", sa.Integer(), sa.ForeignKey("agents.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_actions_project_id", "actions", ["project_id"])
    op.create_table(
        "action_next",
        sa.Column("action_id", sa.Integer(), sa.ForeignKey("actions.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("next_id", sa.Integer(), sa.ForeignKey("actions.id", ondelete="CASCADE"), primary_key=True),
    )
    op.create_index("ix_action_next_next_id", "action_next", ["next_id"])
    op.create_table(
        "action_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("action_id", sa.Integer(), sa.ForeignKey("actions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("after_run_id", sa.Integer(), sa.ForeignKey("action_runs.id", ondelete="SET NULL"), nullable=True),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("exit_code", sa.Integer(), nullable=True),
        sa.Column("values", sa.JSON(), nullable=False),
        sa.Column("started_by", sa.String(200), nullable=False),
        sa.Column("output", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_action_runs_project_id", "action_runs", ["project_id"])
    op.create_index("ix_action_runs_action_id", "action_runs", ["action_id"])
    op.create_index("ix_action_runs_status", "action_runs", ["status"])
    op.add_column("jobs", sa.Column("action_run_id", sa.Integer(), nullable=True))
    op.create_index("ix_jobs_action_run_id", "jobs", ["action_run_id"])


def downgrade() -> None:
    op.drop_index("ix_jobs_action_run_id", "jobs")
    with op.batch_alter_table("jobs") as batch:
        batch.drop_column("action_run_id")
    op.drop_table("action_runs")
    op.drop_table("action_next")
    op.drop_table("actions")
