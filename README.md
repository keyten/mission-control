# mission-control

## Run locally

Install [uv](https://docs.astral.sh/uv/getting-started/installation/), then run these commands from the project directory.

```sh
uv sync --locked
uv run --locked mission-control doctor
```

uv uses the Python 3.12 version pin in `.python-version` and installs it if needed. SQLite is included with Python through `sqlite3` and requires no database server. The `doctor` command checks SQLite in memory and solves a small OR-Tools CP-SAT model.

The lockfile includes prebuilt OR-Tools wheels for Windows x86-64, macOS on Intel and Apple silicon, and glibc-based Linux x86-64 and ARM64. See the [OR-Tools release files](https://pypi.org/project/ortools/9.15.6755/#files).

## Run tests

```sh
uv run --locked pytest
```

Use `uv add <package>` for application dependencies and `uv add --dev <package>` for development dependencies. Commit changes to `pyproject.toml` and `uv.lock` together.
