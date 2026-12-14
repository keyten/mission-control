import pytest

from mission_control import db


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
