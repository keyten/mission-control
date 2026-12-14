import re
import subprocess
import sys
from pathlib import Path
from shutil import copyfile

import pytest
from typer.testing import CliRunner

from mission_control import backend, db
from mission_control.cli import app


def test_doctor_checks_sqlite_and_cp_sat() -> None:
    result = CliRunner().invoke(app, ["doctor"])

    assert result.exit_code == 0, result.output
    assert "SQLite " in result.output
    assert "OR-Tools CP-SAT OK" in result.output


@pytest.mark.parametrize("existing_secret", [None, "", "previous-local-test-signing-secret"])
def test_local_setup_saves_and_preserves_signing_secret(
    tmp_path: Path, existing_secret: str | None
) -> None:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    source = Path(__file__).resolve().parents[1] / "scripts" / "setup_local.py"
    setup = copyfile(source, scripts / source.name)
    database = tmp_path / "db.sqlite3"
    env = tmp_path / ".env.mission-control"
    secret_setting = f"export {backend.JWT_SECRET_ENV} = {existing_secret!r}"
    if existing_secret is not None:
        env.write_text(f"MESSAGE=keep-me\n{secret_setting}", encoding="utf-8")

    result = subprocess.run([sys.executable, setup], check=True, capture_output=True, text=True)
    config = env.read_text(encoding="utf-8")
    assert db.DATABASE_PATH_ENV in config
    if existing_secret is not None:
        assert "MESSAGE=keep-me\n" in config
    if existing_secret:
        assert secret_setting in config
    else:
        match = re.search(rf"^{backend.JWT_SECRET_ENV}=([A-Za-z0-9_-]{{43}})$", config, re.MULTILINE)
        assert match is not None
        assert match[1] not in result.stdout + result.stderr
    with db.transaction(database_path=database) as tx:
        assert tx.connection.execute("SELECT username FROM users").fetchall() == []

    subprocess.run([sys.executable, setup], check=True, capture_output=True)
    assert env.read_text(encoding="utf-8") == config
