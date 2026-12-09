"""crawl_event table: timestamped crawler events for live stream + replay

Revision ID: 0003_crawl_event
Revises: 0002_page_body
Create Date: 2026-12-08
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003_crawl_event"
down_revision: str | None = "0002_page_body"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "crawl_event",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "crawl_id",
            sa.Integer(),
            sa.ForeignKey("crawl.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("type", sa.String(length=40), nullable=False),
        sa.Column("ts", sa.Float(), nullable=False),
        sa.Column("url", sa.Text(), nullable=True),
        sa.Column("parent_url", sa.Text(), nullable=True),
        sa.Column("domain", sa.String(length=253), nullable=True),
        sa.Column("depth", sa.Integer(), nullable=True),
        sa.Column("http_status", sa.Integer(), nullable=True),
        sa.Column("duration_ms", sa.Float(), nullable=True),
        sa.Column("worker", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(length=40), nullable=True),
        sa.Column("data", sa.JSON(), nullable=True),
    )
    op.create_index("ix_crawl_event_crawl_id_id", "crawl_event", ["crawl_id", "id"])
    op.create_index("ix_crawl_event_ts", "crawl_event", ["ts"])


def downgrade() -> None:
    op.drop_index("ix_crawl_event_ts", table_name="crawl_event")
    op.drop_index("ix_crawl_event_crawl_id_id", table_name="crawl_event")
    op.drop_table("crawl_event")
