"""Persistent credentials for the local terminal interface."""

import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from hashlib import sha256
from pathlib import Path
from typing import Concatenate

from . import backend, db

SESSION_PATH_ENV = "MISSION_CONTROL_SESSION_PATH"


def session_path() -> Path:
    database_path = db.resolve_path()
    override = os.environ.get(SESSION_PATH_ENV)
    if override:
        path = Path(override).expanduser().resolve()
        if path == database_path:
            raise RuntimeError(f"Set {SESSION_PATH_ENV} to a file separate from the backend database")
        return path

    if os.name == "nt":
        state_dir = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        state_dir = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    database = os.path.normcase(str(database_path))
    database_key = sha256(os.fsencode(database)).hexdigest()
    return state_dir / "mission-control" / f"{database_key}.sqlite3"


class Session:
    def __init__(self, path: Path) -> None:
        self._path = path
        self.tokens: backend.TokenPair | None = None
        if path.exists():
            with self._connect() as connection:
                row = connection.execute(
                    "SELECT access_token, refresh_token FROM session WHERE id = 1"
                ).fetchone()
            if row is not None:
                self.tokens = backend.TokenPair(backend.AccessToken(row[0]), backend.RefreshToken(row[1]))

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.close(os.open(self._path, os.O_CREAT | os.O_RDWR, 0o600))
        with closing(sqlite3.connect(self._path)) as connection, connection:
            connection.execute("PRAGMA secure_delete = ON")
            connection.execute("""
                CREATE TABLE IF NOT EXISTS session (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    access_token TEXT NOT NULL,
                    refresh_token TEXT NOT NULL
                ) STRICT
            """)
            yield connection

    def sign_in(self, tokens: backend.TokenPair) -> None:
        with self._connect() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO session VALUES (1, ?, ?)",
                (tokens.access_token, tokens.refresh_token),
            )
        self.tokens = tokens

    def sign_out(self) -> None:
        if self.tokens is not None:
            with self._connect() as connection:
                connection.execute(
                    "DELETE FROM session WHERE id = 1 AND refresh_token = ?",
                    (self.tokens.refresh_token,),
                )
            self.tokens = None

    def call[**Parameters, Result](
        self,
        operation: Callable[Concatenate[backend.AccessToken, Parameters], Result],
        *args: Parameters.args,
        **kwargs: Parameters.kwargs,
    ) -> Result:
        """Call a protected backend operation, renewing access once if needed."""
        tokens = self.tokens
        if tokens is None:
            raise backend.AuthenticationError("Sign in to continue")
        try:
            return operation(tokens.access_token, *args, **kwargs)
        except backend.AuthenticationError:
            pass

        try:
            access = backend.refresh_access_token(tokens.refresh_token)
        except backend.AuthenticationError:
            self.sign_out()
            raise

        # A refresh in another terminal must not overwrite a newer login or undo sign-out.
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE session SET access_token = ?
                WHERE id = 1 AND access_token = ? AND refresh_token = ?
                """,
                (access, tokens.access_token, tokens.refresh_token),
            )
        self.tokens = backend.TokenPair(access, tokens.refresh_token)
        try:
            return operation(access, *args, **kwargs)
        except backend.AuthenticationError:
            self.sign_out()
            raise
