"""Ordered SQLite migrations for Mission Control."""

from collections.abc import Callable
from sqlite3 import Connection


def _initial_schema(connection: Connection) -> None:
    """Reserve the first migration for the empty prototype database."""


_MIGRATIONS: tuple[Callable[[Connection], None], ...] = (_initial_schema,)


def migrate(connection: Connection) -> None:
    """Apply pending migrations in a transaction controlled by the caller."""
    (current_version,) = connection.execute("PRAGMA user_version").fetchone()
    if not 0 <= current_version <= len(_MIGRATIONS):
        raise RuntimeError(f"Unsupported database schema version {current_version}")

    for version, migration in enumerate(_MIGRATIONS[current_version:], start=current_version + 1):
        migration(connection)
        connection.execute(f"PRAGMA user_version = {version}")
