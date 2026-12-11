from typer.testing import CliRunner

from mission_control.cli import app


def test_doctor_checks_sqlite_and_cp_sat() -> None:
    result = CliRunner().invoke(app, ["doctor"])

    assert result.exit_code == 0, result.output
    assert "SQLite " in result.output
    assert "OR-Tools CP-SAT OK" in result.output
