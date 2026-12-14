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

## Open the terminal interface

Set `MISSION_CONTROL_JWT_SECRET` to a stable, randomly generated secret of at least 32 bytes. Generate a value with `uv run --no-sync python -c "import secrets; print(secrets.token_urlsafe(32))"` and add it to the ignored `.env.mission-control` file as `MISSION_CONTROL_JWT_SECRET=<generated value>`. Keep the same value between runs so existing sessions remain valid.

```sh
uv run --no-sync --env-file .env.mission-control mission-control
```

Choose **Sign up as director** to set up an organization and its permanent crew and approval settings. Directors can create mission lead and crew member accounts. All three roles sign in from the same menu. The organization view is available to all roles, and each role gets its own actions for the organization roster, its missions, or its assignments.

Exiting the terminal keeps the session for the next launch. **Sign out** clears the saved session. The CLI saves both tokens in a per-database SQLite session file under `%LOCALAPPDATA%/mission-control` on Windows or `${XDG_STATE_HOME:-~/.local/state}/mission-control` on macOS and Linux. Set `MISSION_CONTROL_SESSION_PATH` to use a different file. The CLI automatically renews expired access and asks you to sign in again when renewal fails.

## Backend authentication

`signup_director` and `signin` return a token pair. Pass its `access_token` as the first argument to protected backend functions. Access tokens expire after 15 minutes. Pass the `refresh_token` to `refresh_access_token` to get another access token. The same refresh token can be used until its seven-day expiry.

## Run tests

```sh
uv run --locked pytest
```

The CLI end-to-end tests launch the installed `mission-control` program against a fresh, migrated SQLite database and a separate session file per test. They set `MISSION_CONTROL_DB_PATH`, `MISSION_CONTROL_SESSION_PATH`, and a test-only signing secret in the subprocess environment.

```sh
uv run --locked pytest tests/test_cli_e2e.py
```

`db.initialize(path)` and `db.transaction(database_path=path)` also accept an explicit path that takes precedence over `MISSION_CONTROL_DB_PATH`.

Use `uv add <package>` for application dependencies and `uv add --dev <package>` for development dependencies. Commit changes to `pyproject.toml` and `uv.lock` together.
