# mission-control

## Install locally

Run this command from the project directory after installing uv. [uv installation guide](https://docs.astral.sh/uv/getting-started/installation/)

```sh
uv run --locked --no-dev python scripts/setup_local.py
```

This installs the project and its locked dependencies, creates or migrates `db.sqlite3`, and saves the database path and a generated JWT signing secret in the ignored `.env.mission-control` file. Rerunning setup applies pending migrations and keeps the saved secret. Upgrading from the earlier session format requires a fresh sign-in.

uv uses the Python 3.12 version pin in `.python-version` and installs it if needed. SQLite is included with Python through `sqlite3` and requires no database server.

The lockfile includes prebuilt OR-Tools wheels for Windows x86-64, macOS on Intel and Apple silicon, and glibc-based Linux x86-64 and ARM64. See the [OR-Tools release files](https://pypi.org/project/ortools/9.15.6755/#files).

## Open the terminal interface

```sh
uv run --no-sync --env-file .env.mission-control mission-control
```

Choose **Sign up as director** to set up an organization and its permanent crew and approval settings. Directors can create mission lead and crew member accounts. All three roles sign in from the same menu. The organization view is available to all roles, and each role gets its own actions for the organization roster, its missions, or its assignments.

The CLI can restore sessions across launches using Windows Credential Manager, macOS Keychain, or a Linux Secret Service vault. If the vault is unavailable, credentials stay in memory and the session ends when the terminal exits normally. The per-database SQLite file only coordinates access to the vault. Set `MISSION_CONTROL_SESSION_PATH` to choose a different local session slot. **Sign out** revokes the session immediately, including its use in other terminals.

## Backend authentication

`signup_director` and `signin` return a token pair. Pass its `access_token` as the first argument to protected backend functions. Access tokens last up to 15 minutes. Pass the `refresh_token` to `refresh_access_token` and replace both tokens with the returned pair. A refresh token is single-use. Replaying it revokes its session, and the original seven-day session deadline applies across rotations. Call `revoke_session` with the refresh token to sign out. Directors can disable or restore accounts from the organization roster or use `set_user_disabled`. Disabling invalidates all of that account's sessions.

Approval and rejection requests identify the review step shown to the director. A decision from a stale screen requires a fresh review. A mission lead can withdraw a pending invitation from the mission screen. Invitations expire after seven days, and each position can have up to ten outstanding invitations. Cancelled invitations remain in the history and can be replaced. Existing pending invitations receive a seven-day window when the database is upgraded.

## Run tests

```sh
uv run --locked pytest
```

The CLI end-to-end tests launch the installed `mission-control` program against a fresh SQLite database and a test credential store. They set `MISSION_CONTROL_DB_PATH`, `MISSION_CONTROL_SESSION_PATH`, and a test-only signing secret in the subprocess environment.

```sh
uv run --locked pytest tests/test_cli_e2e.py
```

`db.initialize(path)` and `db.transaction(database_path=path)` also accept an explicit path that takes precedence over `MISSION_CONTROL_DB_PATH`.

Use `uv add <package>` for application dependencies and `uv add --dev <package>` for development dependencies. Commit changes to `pyproject.toml` and `uv.lock` together.
