"""trigram index on tenders.external_ref, for search by tender number

Revision ID: 0021
Revises: 0020

GET /tenders?q= now matches the tender number as well as the title
(`title ILIKE '%q%' OR external_ref ILIKE '%q%'`). With a trigram index on
both columns Postgres answers the OR as a BitmapOr of two index scans; without
the second one the whole query falls back to a sequential scan.

Postgres-only, like 0005. pg_trgm was enabled there.
"""
from alembic import op

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_tenders_external_ref_trgm "
        "ON tenders USING gin (external_ref gin_trgm_ops)"
    )


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute("DROP INDEX IF EXISTS idx_tenders_external_ref_trgm")
