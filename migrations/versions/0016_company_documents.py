"""company_documents: uploaded company files and the facts read from them

The files themselves go to Cloudflare R2, not here: Neon's free plan has about
0.5 GB of storage. This table holds only the key to the object and the fields
the user confirmed. Cascades with the company row, like wishlist_items.

Revision ID: 0016
Revises: 0015
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

JSONType = sa.JSON().with_variant(JSONB(), "postgresql")

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "company_documents",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("company_id", sa.Integer,
                  sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
        sa.Column("doc_type", sa.Text, nullable=False),
        sa.Column("filename", sa.Text, nullable=False),
        sa.Column("storage_key", sa.Text, nullable=False, unique=True),
        sa.Column("content_type", sa.Text, nullable=False),
        sa.Column("size_bytes", sa.Integer, nullable=False),
        sa.Column("fields", JSONType, nullable=False, server_default="{}"),
        sa.Column("confirmed", sa.Boolean, nullable=False, server_default="false"),
        sa.Column("issued_on", sa.Date),
        sa.Column("expires_on", sa.Date),
        sa.Column("created_at", sa.DateTime, nullable=False),
    )
    # Always read as "this company's documents, newest first"; also covers the FK.
    op.create_index("ix_company_documents_company", "company_documents",
                    ["company_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_company_documents_company", table_name="company_documents")
    op.drop_table("company_documents")
