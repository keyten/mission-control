import sqlite3
from contextlib import closing

import pytest

from mission_control import db, migrations


def test_initialize_is_repeatable(tmp_path, monkeypatch) -> None:
    database_path = tmp_path / "test.sqlite3"
    monkeypatch.setenv(db.DATABASE_PATH_ENV, str(database_path))

    db.initialize()
    with db.transaction(write=True) as tx:
        version = tx.connection.execute("PRAGMA user_version").fetchone()
        assert version == (2,)
        assert tx.connection.execute("SELECT id FROM organizations").fetchall() == []
        tx.connection.execute("CREATE TABLE probe (value TEXT)")
        tx.connection.execute("INSERT INTO probe VALUES ('preserved')")

    db.initialize()

    with db.transaction() as tx:
        assert tx.connection.execute("PRAGMA user_version").fetchone() == version
        assert tx.connection.execute("SELECT value FROM probe").fetchall() == [("preserved",)]


def test_explicit_db_path_overrides_environment(tmp_path, monkeypatch) -> None:
    configured_path = tmp_path / "configured.sqlite3"
    explicit_path = tmp_path / "alternate db.sqlite3"
    monkeypatch.setenv(db.DATABASE_PATH_ENV, str(configured_path))

    db.initialize(explicit_path)
    with pytest.raises(ValueError, match="abort"):
        with db.transaction(write=True, database_path=explicit_path) as tx:
            tx.connection.execute("CREATE TABLE probe (value TEXT)")
            raise ValueError("abort")

    with db.transaction(database_path=explicit_path) as tx:
        assert tx.connection.execute(
            "SELECT name FROM sqlite_schema WHERE type = 'table' AND name = 'probe'"
        ).fetchall() == []
    assert explicit_path.is_file()
    assert not configured_path.exists()


@pytest.fixture
def version_one_database(tmp_path):
    path = tmp_path / "version-one.sqlite3"
    # The first release only recorded a schema version.
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA user_version = 1")
    return path


def test_initialize_upgrades_a_version_one_database(version_one_database):
    db.initialize(version_one_database)

    with db.transaction(database_path=version_one_database) as tx:
        assert tx.connection.execute("PRAGMA user_version").fetchone() == (2,)
        assert tx.connection.execute("SELECT id FROM organizations").fetchall() == []


def test_failed_upgrade_rolls_back_schema_and_version(version_one_database, monkeypatch):
    def fail_migration(connection):
        connection.execute("CREATE TABLE interrupted_upgrade (value TEXT)")
        raise RuntimeError("interrupted upgrade")

    with monkeypatch.context() as patch:
        patch.setattr(migrations, "_MIGRATIONS", (*migrations._MIGRATIONS, fail_migration))
        with pytest.raises(RuntimeError, match="interrupted upgrade"):
            db.initialize(version_one_database)

    with db.transaction(database_path=version_one_database) as tx:
        assert tx.connection.execute("PRAGMA user_version").fetchone() == (1,)
        assert tx.connection.execute("SELECT name FROM sqlite_schema").fetchall() == []

    db.initialize(version_one_database)
    with db.transaction(database_path=version_one_database) as tx:
        assert tx.connection.execute("PRAGMA user_version").fetchone() == (2,)
        assert tx.connection.execute("SELECT id FROM organizations").fetchall() == []
