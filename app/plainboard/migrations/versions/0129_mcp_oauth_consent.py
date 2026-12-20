"""Store MCP OAuth clients, grants and pending sign-in continuations."""

import sqlalchemy as sa
from alembic import op

revision = "0129"
down_revision = "0128"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("oidc_transactions", sa.Column("mcp_request", sa.String(64)))
    # An MCP connection's own session: never a browser's login.
    op.add_column("user_sessions", sa.Column("mcp", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_table(
        "mcp_oauth_clients",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("metadata_json", sa.JSON(), nullable=False),
        sa.Column("secret", sa.Text()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_mcp_oauth_clients_created_at", "mcp_oauth_clients", ["created_at"])
    op.create_table(
        "mcp_oauth_grants",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("client_id", sa.String(64), sa.ForeignKey("mcp_oauth_clients.id", ondelete="CASCADE"), nullable=False),
        sa.Column("resource", sa.String(512), nullable=False),
        sa.Column("authorization", sa.JSON(), nullable=False),
        sa.Column("session_id", sa.String(64), sa.ForeignKey("oidc_sessions.session_id", ondelete="CASCADE")),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE")),
        sa.Column("session_version", sa.Integer()),
        sa.Column("read_only", sa.Boolean()),
        sa.Column("code_hash", sa.String(64), unique=True),
        sa.Column("access_hash", sa.String(64), unique=True),
        sa.Column("access_expires_at", sa.DateTime()),
        sa.Column("refresh_hash", sa.String(64), unique=True),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("last_used_at", sa.DateTime()),
    )
    for column in ("client_id", "session_id", "user_id", "expires_at"):
        op.create_index(f"ix_mcp_oauth_grants_{column}", "mcp_oauth_grants", [column])
    op.create_table(
        "mcp_oauth_spent_refresh",
        sa.Column("token_hash", sa.String(64), primary_key=True),
        sa.Column("grant_id", sa.String(64), sa.ForeignKey("mcp_oauth_grants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_mcp_oauth_spent_refresh_grant_id", "mcp_oauth_spent_refresh", ["grant_id"])


def downgrade() -> None:
    op.drop_table("mcp_oauth_spent_refresh")
    op.drop_table("mcp_oauth_grants")
    op.drop_table("mcp_oauth_clients")
    with op.batch_alter_table("user_sessions") as batch:
        batch.drop_column("mcp")
    op.drop_column("oidc_transactions", "mcp_request")
