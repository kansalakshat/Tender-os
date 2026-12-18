"""private tender bids and clarification questions

Revision ID: 0022
Revises: 0021
"""
import sqlalchemy as sa
from alembic import op

from app.models import JSONType

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "private_bids",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("tender_id", sa.Integer,
                  sa.ForeignKey("private_tenders.id", ondelete="CASCADE"), nullable=False),
        sa.Column("company_id", sa.Integer,
                  sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.Integer, sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("status", sa.Text, nullable=False, server_default="draft"),
        sa.Column("bid_no", sa.Integer),
        sa.Column("draft", JSONType, nullable=False, server_default="{}"),
        sa.Column("sealed", JSONType),
        sa.Column("withdrawals", sa.Integer, nullable=False, server_default="0"),
        sa.Column("submitted_at", sa.DateTime),
        sa.Column("withdrawn_at", sa.DateTime),
        sa.Column("created_at", sa.DateTime),
        sa.Column("updated_at", sa.DateTime),
        sa.UniqueConstraint("tender_id", "company_id", name="uq_private_bids_tender_company"),
        sa.UniqueConstraint("tender_id", "bid_no", name="uq_private_bids_tender_bid_no"),
    )
    op.create_index("ix_private_bids_company", "private_bids", ["company_id", "updated_at"])
    op.create_table(
        "private_questions",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("tender_id", sa.Integer,
                  sa.ForeignKey("private_tenders.id", ondelete="CASCADE"), nullable=False),
        sa.Column("company_id", sa.Integer,
                  sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.Integer, sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("question", sa.Text, nullable=False),
        sa.Column("answer", sa.Text),
        sa.Column("asked_at", sa.DateTime),
        sa.Column("answered_at", sa.DateTime),
    )
    op.create_index("ix_private_questions_tender", "private_questions", ["tender_id", "asked_at"])


def downgrade():
    op.drop_index("ix_private_questions_tender", table_name="private_questions")
    op.drop_table("private_questions")
    op.drop_index("ix_private_bids_company", table_name="private_bids")
    op.drop_table("private_bids")
