"""Add OIDC identities, authorization transactions, and session credentials."""

import sqlalchemy as sa
from alembic import op

revision = "0107"
down_revision = "0106"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "oidc_identities",
        sa.Column("issuer", sa.String(512), primary_key=True),
        sa.Column("subject", sa.String(255), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
    )
    op.create_index("ix_oidc_identities_user_id", "oidc_identities", ["user_id"])
    op.create_table(
        "oidc_transactions",
        sa.Column("state_hash", sa.String(64), primary_key=True),
        sa.Column("browser_hash", sa.String(64), nullable=False),
        sa.Column("verifier", sa.String(128), nullable=False),
        sa.Column("nonce", sa.String(128), nullable=False),
        sa.Column("link_session_id", sa.String(64)),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_oidc_transactions_expires_at", "oidc_transactions", ["expires_at"])
    op.create_table(
        "oidc_sessions",
        sa.Column("session_id", sa.String(64), sa.ForeignKey("user_sessions.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("issuer", sa.String(512), nullable=False),
        sa.Column("subject", sa.String(255), nullable=False),
        sa.Column("refresh_token", sa.Text()),
        sa.Column("refresh_at", sa.DateTime(), nullable=False),
        sa.Column("refresh_lease_until", sa.DateTime()),
        sa.Column("id_token", sa.Text()),
    )
    with op.batch_alter_table("users") as batch:
        batch.add_column(sa.Column("admin_from_oidc", sa.Boolean(), nullable=False, server_default=sa.false()))
    with op.batch_alter_table("user_sessions") as batch:
        batch.add_column(sa.Column("oidc", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    with op.batch_alter_table("user_sessions") as batch:
        batch.drop_column("oidc")
    with op.batch_alter_table("users") as batch:
        batch.drop_column("admin_from_oidc")
    op.drop_table("oidc_sessions")
    op.drop_table("oidc_transactions")
    op.drop_table("oidc_identities")
