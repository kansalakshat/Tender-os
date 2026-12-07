"""Migration 0019 indexes each sector's regex. Its copies must stay what
geo.sector_clause sends, or the planner silently stops using the index."""
import importlib.util
from pathlib import Path

from sqlalchemy.dialects import postgresql

from app.geo import sector_clause
from app.matching import SECTOR_PATTERNS


def test_migration_patterns_match_what_the_filter_sends():
    path = Path(__file__).parent.parent / "migrations" / "versions" / "0019_sector_indexes.py"
    spec = importlib.util.spec_from_file_location("m0019", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert set(mod.SECTORS) == set(SECTOR_PATTERNS), "a sector was added or removed: new migration"
    for key, pattern in mod.SECTORS.items():
        sql = sector_clause(key, "postgresql").compile(dialect=postgresql.dialect())
        assert "~*" in str(sql)
        assert list(sql.params.values()) == [pattern], f"{key} changed: new migration"
