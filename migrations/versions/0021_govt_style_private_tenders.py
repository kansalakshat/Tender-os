"""government-style private tenders: Tender ID, notice fields, dates, documents

Private tenders are published the way CPPP/GePNIC publishes them: basic
details, covers, fee and EMD, work item, BOQ items, critical dates, documents
and bid openers. Adds to private_tenders:

- tender_no: the number in TDLEO_000001, given when a tender first goes live
  (unique, never reused);
- reference_no: the buyer's own NIT number;
- nit: the notice fields app/private_nit.py validates (JSON);
- docs: the tender documents, files in R2 (JSON);
- submission_end / opening_at: the exact bid end and opening times (UTC).

A draft is now saved one page at a time, so the columns filled on later pages
(title, work, scope, state, deadline, contact) may be empty until it is sent.
The checks before a tender goes live make sure they are filled.

Revision ID: 0021
Revises: 0020
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

JSONType = sa.JSON().with_variant(JSONB(), "postgresql")

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None

_NOW_OPTIONAL = (("title", sa.Text), ("work", sa.Text), ("scope", sa.Text),
                 ("state", sa.Text), ("deadline", sa.Date), ("contact_name", sa.Text),
                 ("contact_email", sa.Text))


def upgrade() -> None:
    with op.batch_alter_table("private_tenders") as t:
        t.add_column(sa.Column("tender_no", sa.Integer))
        t.add_column(sa.Column("reference_no", sa.Text))
        t.add_column(sa.Column("nit", JSONType, nullable=False, server_default="{}"))
        t.add_column(sa.Column("docs", JSONType, nullable=False, server_default="[]"))
        t.add_column(sa.Column("submission_end", sa.DateTime))
        t.add_column(sa.Column("opening_at", sa.DateTime))
        for name, kind in _NOW_OPTIONAL:
            t.alter_column(name, existing_type=kind(), nullable=True)
        t.create_unique_constraint("uq_private_tenders_tender_no", ["tender_no"])


def downgrade() -> None:
    # Drafts saved after this revision may have empty columns; they cannot go
    # back under NOT NULL. Delete those drafts first, deliberately, by hand.
    with op.batch_alter_table("private_tenders") as t:
        t.drop_constraint("uq_private_tenders_tender_no", type_="unique")
        for name, kind in _NOW_OPTIONAL:
            t.alter_column(name, existing_type=kind(), nullable=False)
        for name in ("opening_at", "submission_end", "docs", "nit", "reference_no", "tender_no"):
            t.drop_column(name)
