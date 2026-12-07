"""bid_results: finished GeM bids (L1/L2/L3, award value), last 6 months only

Deliberately not rows in `tenders`: that table holds active tenders only, and
the purge there must never touch these. Kept small for Neon's free storage:
result fields only, purged past 6 months by bid_end_date (hence its index).

Revision ID: 0017
Revises: 0016
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

JSONType = sa.JSON().with_variant(JSONB(), "postgresql")

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "bid_results",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("bid_number", sa.Text, nullable=False, unique=True),
        sa.Column("item", sa.Text, nullable=False),
        sa.Column("buyer", sa.Text),
        sa.Column("department", sa.Text),
        sa.Column("quantity", sa.Integer),
        sa.Column("bid_end_date", sa.Date),
        sa.Column("awarded_on", sa.Date),
        sa.Column("award_value", sa.Numeric),
        sa.Column("bidders", JSONType, nullable=False, server_default="[]"),
        sa.Column("result_url", sa.Text, nullable=False),
        sa.Column("fetched_at", sa.DateTime, nullable=False),
    )
    op.create_index("ix_bid_results_end", "bid_results", ["bid_end_date"])


def downgrade() -> None:
    op.drop_index("ix_bid_results_end", table_name="bid_results")
    op.drop_table("bid_results")
