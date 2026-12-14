# mission-control

## Run locally

Install [uv](https://docs.astral.sh/uv/getting-started/installation/), then run these commands from the project directory.

```sh
uv sync --locked
uv run --no-sync python scripts/setup_local.py
uv run --no-sync --env-file .env.mission-control mission-control doctor
```

`uv sync --locked` installs the project and its locked dependencies. The setup script creates `db.sqlite3` in the project directory, applies pending migrations, and writes the database path to `MISSION_CONTROL_DB_PATH` in `.env.mission-control`. Rerun setup to apply new migrations to the same database.

uv uses the Python 3.12 version pin in `.python-version` and installs it if needed. SQLite is included with Python through `sqlite3` and requires no database server. The `doctor` command checks SQLite in memory and solves a small OR-Tools CP-SAT model.

The lockfile includes prebuilt OR-Tools wheels for Windows x86-64, macOS on Intel and Apple silicon, and glibc-based Linux x86-64 and ARM64. See the [OR-Tools release files](https://pypi.org/project/ortools/9.15.6755/#files).

## Backend authentication

Set `MISSION_CONTROL_JWT_SECRET` in the backend process environment to a stable, randomly generated secret of at least 32 bytes. For example, generate a value with `uv run --no-sync python -c "import secrets; print(secrets.token_urlsafe(32))"`. Changing the secret invalidates previously issued tokens.

`signup_director` and `signin` return a token pair. Pass its `access_token` as the first argument to protected backend functions. Access tokens expire after 15 minutes. Pass the `refresh_token` to `refresh_access_token` to get another access token. The same refresh token can be used until its seven-day expiry.

## Run tests

```sh
uv run --locked pytest
```

Tests can point `MISSION_CONTROL_DB_PATH` at a temporary SQLite file, then call `db.initialize()` to migrate it. `db.initialize(path)` and `db.transaction(database_path=path)` also accept an explicit path that takes precedence over the environment.

Use `uv add <package>` for application dependencies and `uv add --dev <package>` for development dependencies. Commit changes to `pyproject.toml` and `uv.lock` together.
