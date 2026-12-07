"""index tenders.organization (live rows) and tenders.last_updated_at

Revision ID: 0018
Revises: 0017

Measured with EXPLAIN ANALYZE on a 66k-row copy of the corpus:

  * One buyer's open tenders (/buyer, and "more from this buyer" on every
    tender page) filter on `organization = ...`, which had no index: a Seq
    Scan, 141 ms for the page and 104 ms for its count. With a partial index
    on live rows: 0.6 ms and 0.2 ms. 616 kB.
  * Every signed-in page reads `count(*), max(last_updated_at)` to see whether
    the cached match candidates are stale, and then fetches the rows whose
    last_updated_at moved. Both were Seq Scans of the whole table (96 ms and
    71 ms); with an index, an index-only scan (29 ms) and 0.08 ms.

CONCURRENTLY, outside the migration transaction, like 0008, so building them
does not block an ingest writing to tenders at the same time.

Postgres-only. SQLite tests build from the models, which declare both.
"""
from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    with op.get_context().autocommit_block():
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_tenders_live_org "
            "ON tenders (organization) WHERE duplicate_of IS NULL"
        )
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_tenders_last_updated "
            "ON tenders (last_updated_at)"
        )


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_tenders_last_updated")
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_tenders_live_org")
