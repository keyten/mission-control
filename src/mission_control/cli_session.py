"""Local terminal sessions persisted through the operating system credential store."""

import json
import os
import sqlite3
import sys
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from hashlib import sha256
from pathlib import Path
from typing import Concatenate

from keyring.backend import KeyringBackend
from keyring.errors import KeyringError

from . import backend, db

SESSION_PATH_ENV = "MISSION_CONTROL_SESSION_PATH"
_CREDENTIAL_ACCOUNT = "Mission Control session"


def session_path() -> Path:
    database_path = db.resolve_path()
    override = os.environ.get(SESSION_PATH_ENV)
    if override:
        path = Path(override).expanduser().resolve()
        if path == database_path or (path.exists() and database_path.exists() and path.samefile(database_path)):
            raise RuntimeError(f"Set {SESSION_PATH_ENV} to a file separate from the backend database")
        return path

    if os.name == "nt":
        state_dir = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        state_dir = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    database = os.path.normcase(str(database_path))
    database_key = sha256(os.fsencode(database)).hexdigest()
    return state_dir / "mission-control" / f"{database_key}.sqlite3"


def _system_keyring() -> KeyringBackend | None:
    """Select an OS vault directly, without loading user-configured backends."""
    try:
        if sys.platform == "win32":
            from keyring.backends.Windows import WinVaultKeyring

            vault = WinVaultKeyring()
        elif sys.platform == "darwin":
            from keyring.backends.macOS import Keyring

            vault = Keyring()
        else:
            from keyring.backends.SecretService import Keyring

            vault = Keyring()
        return vault if vault.priority > 0 else None
    except (ImportError, KeyringError, RuntimeError):
        return None


class Session:
    def __init__(self, path: Path) -> None:
        self._path = path
        slot = sha256(os.fsencode(os.path.normcase(str(path.resolve())))).hexdigest()
        self._credential_service = f"Mission Control {slot}"
        self._vault = _system_keyring()
        self.tokens: backend.TokenPair | None = None

        if path.exists():
            with self._locked_cache() as connection:
                # Previous releases wrote bearer tokens here. Their JWTs are invalid
                # under the new session protocol. Erase those rows from the cache.
                connection.execute("PRAGMA secure_delete = ON")
                connection.execute("DROP TABLE IF EXISTS session")
                self.tokens = self._read()

    @property
    def persistent(self) -> bool:
        return self._vault is not None

    @contextmanager
    def _locked_cache(self) -> Iterator[sqlite3.Connection]:
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.close(os.open(self._path, os.O_CREAT | os.O_RDWR, 0o600))
        with closing(sqlite3.connect(self._path)) as connection, connection:
            # Serialize vault reads and writes for this local session slot across terminals.
            connection.execute("BEGIN IMMEDIATE")
            yield connection

    def _read(self) -> backend.TokenPair | None:
        if self._vault is None:
            return None
        try:
            value = self._vault.get_password(self._credential_service, _CREDENTIAL_ACCOUNT)
        except Exception:
            # Some OS vaults raise platform-specific errors outside KeyringError.
            self._vault = None
            return None
        if value is None:
            return None
        try:
            fields = json.loads(value)
        except ValueError:
            return None
        if not isinstance(fields, list) or len(fields) != 3:
            return None
        access, refresh, session_id = fields
        if not all(isinstance(field, str) and field for field in fields):
            return None
        return backend.TokenPair(backend.AccessToken(access), backend.RefreshToken(refresh), session_id)

    def _save(self, tokens: backend.TokenPair) -> None:
        if self._vault is not None:
            value = json.dumps((tokens.access_token, tokens.refresh_token, tokens.session_id))
            try:
                self._vault.set_password(self._credential_service, _CREDENTIAL_ACCOUNT, value)
            except Exception:
                self._vault = None

    def sign_in(self, tokens: backend.TokenPair) -> None:
        if self._vault is not None:
            with self._locked_cache():
                previous = self._read()
                if previous is not None and previous.session_id != tokens.session_id:
                    self._revoke(previous)
                self._save(tokens)
        self.tokens = tokens

    @staticmethod
    def _revoke(tokens: backend.TokenPair) -> None:
        try:
            backend.revoke_session(tokens.refresh_token)
        except backend.AuthenticationError:
            # An invalid or expired credential cannot be used to refresh the session.
            pass

    def sign_out(self) -> None:
        tokens = self.tokens
        if tokens is None:
            return
        self._revoke(tokens)
        self.tokens = None
        if self._vault is not None:
            with self._locked_cache():
                saved = self._read()
                if self._vault is not None and saved is not None and saved.session_id == tokens.session_id:
                    try:
                        self._vault.delete_password(self._credential_service, _CREDENTIAL_ACCOUNT)
                    except Exception:
                        self._vault = None

    def close(self) -> None:
        if not self.persistent:
            self.sign_out()

    def _renew(self, tokens: backend.TokenPair) -> backend.TokenPair:
        if self._vault is None:
            return backend.refresh_access_token(tokens.refresh_token)
        with self._locked_cache():
            latest = self._read()
            if latest is not None and latest.session_id == tokens.session_id and latest != tokens:
                try:
                    backend.get_current_user(latest.access_token)
                except backend.AuthenticationError:
                    tokens = latest
                else:
                    return latest
            renewed = backend.refresh_access_token(tokens.refresh_token)
            if latest is not None and latest.session_id == tokens.session_id:
                self._save(renewed)
            return renewed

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
            self.tokens = self._renew(tokens)
            return operation(self.tokens.access_token, *args, **kwargs)
        except backend.AuthenticationError:
            self.sign_out()
            raise
