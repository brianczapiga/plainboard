"""Commits in the search index with the ticket and work they came from: their older history is read once more

Commit messages no longer name tickets; the index adds them from the landings (services/search/indexers.commit_contexts).
The cursors of the older history go, so each repository's history is read again from its head: commits whose
ticket PlainBoard knows get that context (embedded again, locally), the others stay as they are.

Revision ID: 0112
Revises: 0111
"""
import sqlalchemy as sa
from alembic import op

revision = "0112"
down_revision = "0111"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql" and bind.execute(sa.text("SELECT to_regclass('search_cursors') IS NOT NULL")).scalar():
        bind.execute(sa.text("DELETE FROM search_cursors WHERE source LIKE 'commit-old:%'"))


def downgrade() -> None:
    pass
