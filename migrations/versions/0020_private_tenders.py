"""private tenders: access requests and the tenders companies post themselves

A company asks once to post private tenders (buyer_access_requests, one row
per company, its papers are company_documents rows). The Tenderleo team
approves it. Its tenders wait in private_tenders until the automatic checks
pass; only then is a normal tenders row written, so a draft or a held tender
never reaches a public page. tender_id is SET NULL when retention purges that
tenders row.

Revision ID: 0020
Revises: 0019
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

JSONType = sa.JSON().with_variant(JSONB(), "postgresql")

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "buyer_access_requests",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("company_id", sa.Integer,
                  sa.ForeignKey("companies.id", ondelete="CASCADE"),
                  nullable=False, unique=True),
        sa.Column("user_id", sa.Integer,
                  sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("status", sa.Text, nullable=False, server_default="pending"),
        sa.Column("gstin", sa.Text, nullable=False),
        sa.Column("contact_name", sa.Text, nullable=False),
        sa.Column("contact_role", sa.Text, nullable=False),
        sa.Column("phone", sa.Text, nullable=False),
        sa.Column("work_kinds", JSONType, nullable=False, server_default="[]"),
        sa.Column("yearly", sa.Text),
        sa.Column("papers", JSONType, nullable=False, server_default="{}"),
        sa.Column("checks", JSONType, nullable=False, server_default="[]"),
        sa.Column("reason", sa.Text),
        sa.Column("team_note", sa.Text),
        sa.Column("decided_by", sa.Text),
        sa.Column("decided_at", sa.DateTime),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("updated_at", sa.DateTime, nullable=False),
    )
    # The team's queue: waiting requests, oldest first.
    op.create_index("ix_buyer_access_requests_status", "buyer_access_requests",
                    ["status", "updated_at"])

    op.create_table(
        "private_tenders",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("company_id", sa.Integer,
                  sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
        sa.Column("status", sa.Text, nullable=False, server_default="draft"),
        sa.Column("title", sa.Text, nullable=False),
        sa.Column("work", sa.Text, nullable=False),
        sa.Column("scope", sa.Text, nullable=False),
        sa.Column("quantity", sa.Numeric),
        sa.Column("unit", sa.Text),
        sa.Column("state", sa.Text, nullable=False),
        sa.Column("district", sa.Text),
        sa.Column("site_address", sa.Text),
        sa.Column("deadline", sa.Date, nullable=False),
        sa.Column("questions_until", sa.Date),
        sa.Column("start_date", sa.Date),
        sa.Column("duration_months", sa.Integer),
        sa.Column("budget_min", sa.Numeric),
        sa.Column("budget_max", sa.Numeric),
        sa.Column("emd", sa.Numeric),
        sa.Column("payment_terms", sa.Text),
        sa.Column("min_turnover", sa.Numeric),
        sa.Column("min_years", sa.Integer),
        sa.Column("similar_work", sa.Numeric),
        sa.Column("must_have", sa.Text),
        sa.Column("preferred", sa.Text),
        sa.Column("contact_name", sa.Text, nullable=False),
        sa.Column("contact_email", sa.Text, nullable=False),
        sa.Column("contact_phone", sa.Text),
        sa.Column("checks", JSONType, nullable=False, server_default="[]"),
        sa.Column("hold_reason", sa.Text),
        sa.Column("decided_by", sa.Text),
        sa.Column("tender_id", sa.Integer,
                  sa.ForeignKey("tenders.id", ondelete="SET NULL")),
        sa.Column("submitted_at", sa.DateTime),
        sa.Column("live_at", sa.DateTime),
        sa.Column("created_at", sa.DateTime, nullable=False),
        sa.Column("updated_at", sa.DateTime, nullable=False),
    )
    op.create_index("ix_private_tenders_company", "private_tenders",
                    ["company_id", "created_at"])
    op.create_index("ix_private_tenders_status", "private_tenders", ["status"])
    # Postgres does not index the referencing side of a foreign key; without
    # this, purging old tenders scans private_tenders once per deleted row.
    op.create_index("ix_private_tenders_tender", "private_tenders", ["tender_id"])


def downgrade() -> None:
    op.drop_index("ix_private_tenders_tender", table_name="private_tenders")
    op.drop_index("ix_private_tenders_status", table_name="private_tenders")
    op.drop_index("ix_private_tenders_company", table_name="private_tenders")
    op.drop_table("private_tenders")
    op.drop_index("ix_buyer_access_requests_status", table_name="buyer_access_requests")
    op.drop_table("buyer_access_requests")
