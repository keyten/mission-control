"""Prepare the checkout's local database and signing configuration."""

import re
from pathlib import Path
from secrets import token_urlsafe
from tempfile import NamedTemporaryFile

from mission_control import backend, db


def _setting_pattern(name: str) -> re.Pattern[str]:
    return re.compile(rf"^[ \t]*(?:export[ \t]+)?{name}[ \t]*=[ \t]*(.*)$", re.MULTILINE)


def _write_setting(contents: str, name: str, value: str) -> str:
    setting = f"{name}={value}"
    updated, count = _setting_pattern(name).subn(lambda _: setting, contents)
    if count:
        return updated
    separator = "\n" if contents and not contents.endswith("\n") else ""
    return f"{contents}{separator}{setting}\n"


def _configure(project_root: Path, database_path: Path) -> None:
    env_path = project_root / ".env.mission-control"
    try:
        contents = env_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        contents = ""

    escaped_path = (
        database_path.as_posix().replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$")
    )
    updated = _write_setting(contents, db.DATABASE_PATH_ENV, f'"{escaped_path}"')
    secret_values = _setting_pattern(backend.JWT_SECRET_ENV).findall(contents)
    if not any(value.partition("#")[0].strip() not in ("", "''", '""') for value in secret_values):
        updated = _write_setting(updated, backend.JWT_SECRET_ENV, token_urlsafe(32))

    if updated == contents:
        return

    env = NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=project_root,
        prefix=".env.mission-control.",
        suffix=".tmp",
        delete=False,
    )
    temp_path = Path(env.name)
    try:
        with env:
            env.write(updated)
        temp_path.replace(env_path)
    finally:
        temp_path.unlink(missing_ok=True)


def main() -> None:
    project_root = Path(__file__).resolve().parents[1]
    database_path = project_root / "db.sqlite3"
    db.initialize(database_path)
    # Serialize config writes with other installers for this checkout.
    with db.transaction(write=True, database_path=database_path):
        _configure(project_root, database_path)

    print(f"Mission Control is ready. Local database at {database_path}")


if __name__ == "__main__":
    main()
