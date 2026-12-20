"""Add source_pages: the older pages of each source that were, or still have to be, read once.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-20
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "source_pages",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "source_id",
            sa.BigInteger(),
            sa.ForeignKey("sources.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default=sa.text("'pending'"), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("error", sa.Text()),
        sa.Column("checked_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "status IN ('pending', 'done', 'failed')", name="ck_source_pages_status"
        ),
        sa.UniqueConstraint("source_id", "url", name="uq_source_pages_source_url"),
    )
    op.execute(
        "CREATE INDEX ix_source_pages_pending ON source_pages (source_id, id) "
        "WHERE status = 'pending'"
    )
    # Only the worker uses this table; the API needs no access.
    op.execute(
        """
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'modelradar_worker') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE source_pages TO modelradar_worker;
          END IF;
          IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'modelradar_api') THEN
            REVOKE ALL ON TABLE source_pages FROM modelradar_api;
          END IF;
        END
        $$;
        """
    )


def downgrade() -> None:
    op.drop_table("source_pages")
