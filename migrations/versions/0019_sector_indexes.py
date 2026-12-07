"""a partial index per sector, so /tenders?sector= stops scanning every title

Revision ID: 0019
Revises: 0018

A sector filter is a case-insensitive regex over every tender title
(geo.sector_clause). Postgres cannot index a regex in general, but it can index
the rows a fixed regex matches: a partial index whose predicate is that exact
regex. The filter's WHERE then implies the predicate, and the count and the page
read only those rows. Measured on 66k open tenders (it_services): count 749 ms
-> 1.5 ms, first page -> 0.06 ms; each index builds in about half a second.

The patterns are copied here, not imported: a migration must still run after
app/ changes. If a pattern in app/matching.py changes, the filter still works
(the planner just stops using that index) -- tests/test_sector_indexes.py fails
until a new migration rebuilds it.

Each is written exactly as sector_clause sends it: Postgres word boundaries, matched with ~*.
"""
from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None

SECTORS = {
    'electrical_power': 'kv\\y|kva\\y|mva\\y|\\yptr\\y|\\ybay\\y|feeder|bifurcat|substation|sub-station|\\ys/s\\y|transformer|electrificat|transmission|\\yht\\y|\\ylt\\y|switchgear|solar|power\\s+(?:project|plant|supply)|electric',
    'vehicle_hire': 'vehicle|bolero|\\yjeep\\y|pickup|sedan|\\ycar\\y|\\ytaxi\\y|tata\\s*407|light\\s+motor|transport',
    'civil_construction': 'construction|\\yroad\\y|paver|building|civil|bridge|culvert|drain|boundary\\s+wall|renovat|\\yrcc\\y|earthwork|\\yepc\\y',
    'medical_pharma': 'medicine|medical|\\ydrug|surgical|hospital|pharma|patholog|diagnostic|x-?ray|ambulance',
    'it_services': 'computer|software|laptop|printer|network|cctv|server|\\yit\\y|hardware|scanner|\\yups\\y|website|digital',
    'office_supplies': 'station[ae]ry|furniture|watercooler|water\\s+cooler|\\yro\\y|printing|photocop|\\ydesk\\y|chair|cupboard',
    'maintenance_amc': '\\yamc\\y|\\ycamc\\y|servicing|maintenance|\\yrepair|overhaul|upkeep',
    'agriculture': 'pesticide|insecticide|fertili[sz]er|\\yseed\\y|chlorpyrifos|agricultur|\\ycrop\\y|manure',
    'industrial_supply': 'consumable|spare|flame\\s+arrestor|steam\\s+seal|\\yvalve\\y|\\ypump\\y|bearing|boiler|turbine|\\ypipe\\y|compressor|lubricant',
    'manpower_security': 'manpower|security|\\yguard\\y|housekeeping|outsourc|\\ylabour\\y|sanitation|cleaning|deployment\\s+of',
    'scrap_auction': '\\yscrap\\y|auction|disposal|condemn',
}

LIVE = "duplicate_of IS NULL"


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    with op.get_context().autocommit_block():
        for key, pattern in SECTORS.items():
            quoted = pattern.replace("'", "''")
            # Driver SQL, not op.execute: that parses ":name" as a bind
            # parameter, and "(?:project|...)" contains one.
            op.get_bind().exec_driver_sql(
                f"CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_tenders_sector_{key} "
                f"ON tenders (deadline, id) WHERE {LIVE} AND title ~* '{quoted}'"
            )
    op.execute("ANALYZE tenders")


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    with op.get_context().autocommit_block():
        for key in SECTORS:
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS idx_tenders_sector_{key}")
