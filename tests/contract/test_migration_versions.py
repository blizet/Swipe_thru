"""Migration versions must identify exactly one SQL file."""
from collections import Counter
from pathlib import Path


def test_migration_versions_are_unique():
    migrations = Path(__file__).resolve().parents[2] / "supabase" / "migrations"
    versions = Counter(path.name.split("_", 1)[0] for path in migrations.glob("*.sql"))
    assert versions, "No migrations found"
    duplicates = [version for version, count in versions.items() if count > 1]
    assert not duplicates, f"Duplicate migration versions: {duplicates}"
