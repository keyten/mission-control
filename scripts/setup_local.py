"""Set up the checkout's local SQLite database after uv syncs dependencies."""

from pathlib import Path
from tempfile import NamedTemporaryFile

from mission_control import db


def main() -> None:
    project_root = Path(__file__).resolve().parents[1]
    database_path = project_root / "db.sqlite3"
    db.initialize(database_path)

    env_path = project_root / ".env.mission-control"
    escaped_path = (
        database_path.as_posix().replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$")
    )
    setting = f'{db.DATABASE_PATH_ENV}="{escaped_path}"\n'
    if not env_path.is_file() or env_path.read_text(encoding="utf-8") != setting:
        env = NamedTemporaryFile(mode="w", encoding="utf-8", dir=project_root, delete=False)
        temp_path = Path(env.name)
        try:
            with env:
                env.write(setting)
            temp_path.replace(env_path)
        finally:
            temp_path.unlink(missing_ok=True)

    print(f"Local database ready at {database_path}")


if __name__ == "__main__":
    main()
