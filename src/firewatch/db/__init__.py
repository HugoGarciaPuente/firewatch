"""Esquema de PostgreSQL: migraciones versionadas y datos de referencia."""

from firewatch.db.migrations import MIGRATIONS, applied_versions, migrate

__all__ = ["MIGRATIONS", "applied_versions", "migrate"]
