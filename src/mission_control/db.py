"""Persistence interfaces for the Mission Control prototype."""

import os
import sqlite3
from contextlib import closing
from pathlib import Path
from types import TracebackType
from typing import NewType

from .migrations import migrate
from .models import (
    ApprovalStep,
    Assignment,
    AssignmentId,
    AssignmentState,
    CrewMemberProfile,
    CrewMemberProfileId,
    CrewRole,
    CrewSkill,
    Mission,
    MissionId,
    MissionState,
    Organization,
    OrganizationId,
    OrganizationSettings,
    PositionId,
    PositionRequirements,
    User,
    UserId,
    UserRole,
)

DATABASE_PATH_ENV = "MISSION_CONTROL_DB_PATH"
PasswordHash = NewType("PasswordHash", str)


class StoredCredentials:
    user: User
    password_hash: PasswordHash


class Transaction:
    def __init__(self, database_path: Path, *, write: bool) -> None:
        self._database_path = database_path
        self._write = write

    def __enter__(self) -> "Transaction":
        mode = "rw" if self._write else "ro"
        connection = sqlite3.connect(f"{self._database_path.as_uri()}?mode={mode}", uri=True)
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("BEGIN IMMEDIATE" if self._write else "BEGIN")
        except BaseException:
            connection.close()
            raise
        self.connection = connection
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        with closing(self.connection):
            if exc_type is None:
                self.connection.commit()
            else:
                self.connection.rollback()


def _resolve_path(database_path: str | Path | None) -> Path:
    if database_path is None:
        database_path = os.environ.get(DATABASE_PATH_ENV)
    if not database_path:
        raise RuntimeError(f"Set {DATABASE_PATH_ENV} or pass an explicit SQLite database path")
    return Path(database_path).expanduser().resolve()


def initialize(database_path: str | Path | None = None) -> None:
    """Create the database file if needed and apply pending migrations."""
    path = _resolve_path(database_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("BEGIN IMMEDIATE")
        migrate(connection)


def transaction(
    *, write: bool = False, database_path: str | Path | None = None
) -> Transaction:
    """Open a transaction on the configured or explicitly selected database."""
    return Transaction(_resolve_path(database_path), write=write)


def create_organization(tx: Transaction, settings: OrganizationSettings) -> Organization:
    ...


def get_organization(tx: Transaction, organization_id: OrganizationId) -> Organization | None:
    ...


def create_user(
    tx: Transaction,
    organization_id: OrganizationId,
    role: UserRole,
    username: str,
    password_hash: PasswordHash,
) -> User:
    ...


def get_user(tx: Transaction, organization_id: OrganizationId, user_id: UserId) -> User | None:
    ...


def list_users(
    tx: Transaction, organization_id: OrganizationId, *, role: UserRole | None = None
) -> list[User]:
    ...


def get_credentials(tx: Transaction, username: str) -> StoredCredentials | None:
    ...


def create_crew_profile(
    tx: Transaction,
    organization_id: OrganizationId,
    user_id: UserId,
    role: CrewRole,
    skills: tuple[CrewSkill, ...],
    available: bool,
) -> CrewMemberProfile:
    ...


def get_crew_profile(
    tx: Transaction, organization_id: OrganizationId, profile_id: CrewMemberProfileId
) -> CrewMemberProfile | None:
    ...


def get_crew_profile_by_user(
    tx: Transaction, organization_id: OrganizationId, user_id: UserId
) -> CrewMemberProfile | None:
    ...


def list_crew_profiles(
    tx: Transaction, organization_id: OrganizationId
) -> list[CrewMemberProfile]:
    ...


def update_crew_availability(
    tx: Transaction,
    organization_id: OrganizationId,
    profile_id: CrewMemberProfileId,
    available: bool,
) -> CrewMemberProfile:
    ...


def create_mission(
    tx: Transaction,
    organization_id: OrganizationId,
    mission_lead_id: UserId,
    positions: tuple[PositionRequirements, ...],
) -> Mission:
    ...


def get_mission(
    tx: Transaction, organization_id: OrganizationId, mission_id: MissionId
) -> Mission | None:
    ...


def list_missions(
    tx: Transaction,
    organization_id: OrganizationId,
    *,
    mission_lead_id: UserId | None = None,
    states: tuple[MissionState, ...] | None = None,
) -> list[Mission]:
    ...


def update_mission_status(
    tx: Transaction,
    organization_id: OrganizationId,
    mission_id: MissionId,
    state: MissionState,
    approval_step: ApprovalStep | None,
) -> Mission:
    ...


def create_assignment(
    tx: Transaction,
    organization_id: OrganizationId,
    mission_id: MissionId,
    position_id: PositionId,
    crew_member_profile_id: CrewMemberProfileId,
) -> Assignment:
    ...


def get_assignment(
    tx: Transaction, organization_id: OrganizationId, assignment_id: AssignmentId
) -> Assignment | None:
    ...


def list_assignments(
    tx: Transaction,
    organization_id: OrganizationId,
    *,
    mission_id: MissionId | None = None,
    crew_member_profile_id: CrewMemberProfileId | None = None,
    states: tuple[AssignmentState, ...] | None = None,
) -> list[Assignment]:
    ...


def update_assignment_state(
    tx: Transaction,
    organization_id: OrganizationId,
    assignment_id: AssignmentId,
    state: AssignmentState,
) -> Assignment:
    ...


def cancel_mission_assignments(
    tx: Transaction,
    organization_id: OrganizationId,
    mission_id: MissionId,
    *,
    states: tuple[AssignmentState, ...] | None = None,
) -> None:
    ...
