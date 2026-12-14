"""Persistence interfaces for the Mission Control prototype."""

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from types import TracebackType
from typing import NewType, cast
from uuid import uuid4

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
    MinimumSkill,
    Mission,
    MissionId,
    MissionPosition,
    MissionState,
    Organization,
    OrganizationId,
    OrganizationSettings,
    PositionId,
    PositionRequirements,
    SkillDefinition,
    SkillName,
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


def resolve_path(database_path: str | Path | None = None) -> Path:
    """Resolve an explicit path or the database configured for the local backend."""
    if database_path is None:
        database_path = os.environ.get(DATABASE_PATH_ENV)
    if not database_path:
        raise RuntimeError(f"Set {DATABASE_PATH_ENV} or pass an explicit SQLite database path")
    return Path(database_path).expanduser().resolve()


def initialize(database_path: str | Path | None = None) -> None:
    """Create the database file if needed and apply pending migrations."""
    path = resolve_path(database_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("BEGIN IMMEDIATE")
        migrate(connection)


def transaction(
    *, write: bool = False, database_path: str | Path | None = None
) -> Transaction:
    """Open a transaction on the configured or explicitly selected database."""
    return Transaction(resolve_path(database_path), write=write)


def create_organization(tx: Transaction, settings: OrganizationSettings) -> Organization:
    organization = Organization()
    organization.id = OrganizationId(str(uuid4()))
    organization.settings = settings
    tx.connection.execute(
        """
        INSERT INTO organizations (id, crew_size, crew_roles, approval_steps, available_skills)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            organization.id,
            settings.crew_size,
            json.dumps(settings.crew_roles),
            json.dumps(settings.approval_steps),
            json.dumps([
                {"name": skill.name, "min_value": skill.min_value, "max_value": skill.max_value}
                for skill in settings.available_skills
            ]),
        ),
    )
    return organization


def get_organization(tx: Transaction, organization_id: OrganizationId) -> Organization | None:
    row = tx.connection.execute(
        """
        SELECT crew_size, crew_roles, approval_steps, available_skills
        FROM organizations WHERE id = ?
        """,
        (organization_id,),
    ).fetchone()
    if row is None:
        return None

    crew_size, crew_roles, approval_steps, available_skills = row
    settings = OrganizationSettings()
    settings.crew_size = crew_size
    settings.crew_roles = tuple(CrewRole(role) for role in json.loads(crew_roles))
    settings.approval_steps = tuple(ApprovalStep(step) for step in json.loads(approval_steps))
    skills = []
    for values in json.loads(available_skills):
        skill = SkillDefinition()
        skill.name = SkillName(values["name"])
        skill.min_value = values["min_value"]
        skill.max_value = values["max_value"]
        skills.append(skill)
    settings.available_skills = tuple(skills)
    organization = Organization()
    organization.id = organization_id
    organization.settings = settings
    return organization


def create_user(
    tx: Transaction,
    organization_id: OrganizationId,
    role: UserRole,
    username: str,
    password_hash: PasswordHash,
) -> User:
    user_id = UserId(str(uuid4()))
    tx.connection.execute(
        """
        INSERT INTO users (id, organization_id, role, username, password_hash)
        VALUES (?, ?, ?, ?, ?)
        """,
        (user_id, organization_id, role, username, password_hash),
    )
    return _user_from_row(user_id, organization_id, role, username)


def _user_from_row(
    user_id: str, organization_id: str, role: str, username: str, disabled: int = 0
) -> User:
    user = User()
    user.id = UserId(user_id)
    user.organization_id = OrganizationId(organization_id)
    user.role = cast(UserRole, role)
    user.username = username
    user.disabled = bool(disabled)
    return user


def get_user(tx: Transaction, organization_id: OrganizationId, user_id: UserId) -> User | None:
    row = tx.connection.execute(
        """SELECT id, organization_id, role, username, disabled
           FROM users WHERE organization_id = ? AND id = ?""",
        (organization_id, user_id),
    ).fetchone()
    return _user_from_row(*row) if row is not None else None


def list_users(
    tx: Transaction, organization_id: OrganizationId, *, role: UserRole | None = None
) -> list[User]:
    rows = tx.connection.execute(
        """
        SELECT id, organization_id, role, username, disabled
        FROM users WHERE organization_id = ? AND (? IS NULL OR role = ?)
        ORDER BY username
        """,
        (organization_id, role, role),
    )
    return [_user_from_row(*row) for row in rows]


def get_credentials(tx: Transaction, username: str) -> StoredCredentials | None:
    row = tx.connection.execute(
        """SELECT id, organization_id, role, username, disabled, password_hash
           FROM users WHERE username = ?""",
        (username,),
    ).fetchone()
    if row is None:
        return None
    *user_fields, password_hash = row
    credentials = StoredCredentials()
    credentials.user = _user_from_row(*user_fields)
    credentials.password_hash = PasswordHash(password_hash)
    return credentials


def set_user_disabled(tx: Transaction, user: User, disabled: bool) -> User:
    tx.connection.execute(
        "UPDATE users SET disabled = ? WHERE id = ? AND organization_id = ?",
        (disabled, user.id, user.organization_id),
    )
    if disabled:
        tx.connection.execute("DELETE FROM auth_sessions WHERE user_id = ?", (user.id,))
    user.disabled = disabled
    return user


def create_auth_session(
    tx: Transaction, session_id: str, user_id: UserId, refresh_id: str, expires_at: int
) -> None:
    tx.connection.execute("DELETE FROM auth_sessions WHERE expires_at <= unixepoch()")
    tx.connection.execute(
        "INSERT INTO auth_sessions VALUES (?, ?, ?, ?)",
        (session_id, user_id, refresh_id, expires_at),
    )


def get_auth_session(tx: Transaction, session_id: str, user_id: UserId) -> tuple[str, int] | None:
    return tx.connection.execute(
        """SELECT refresh_id, expires_at FROM auth_sessions
           WHERE id = ? AND user_id = ? AND expires_at > unixepoch()""",
        (session_id, user_id),
    ).fetchone()


def rotate_auth_session(tx: Transaction, session_id: str, user_id: UserId, refresh_id: str) -> None:
    tx.connection.execute(
        "UPDATE auth_sessions SET refresh_id = ? WHERE id = ? AND user_id = ?",
        (refresh_id, session_id, user_id),
    )


def revoke_auth_session(tx: Transaction, session_id: str, user_id: UserId) -> None:
    tx.connection.execute(
        "DELETE FROM auth_sessions WHERE id = ? AND user_id = ?", (session_id, user_id)
    )


def create_crew_profile(
    tx: Transaction,
    organization_id: OrganizationId,
    user_id: UserId,
    role: CrewRole,
    skills: tuple[CrewSkill, ...],
    available: bool,
) -> CrewMemberProfile:
    row = tx.connection.execute(
        """
        INSERT INTO crew_member_profiles (id, user_id, role, available, skills)
        SELECT ?, id, ?, ?, ? FROM users WHERE id = ? AND organization_id = ?
        RETURNING id, user_id, role, available, skills
        """,
        (
            str(uuid4()),
            role,
            available,
            json.dumps([
                {"skill_name": skill.skill_name, "value": skill.value} for skill in skills
            ]),
            user_id,
            organization_id,
        ),
    ).fetchone()
    if row is None:
        raise LookupError("Crew user not found in organization")
    return _crew_profile_from_row(*row)


def _crew_profile_from_row(
    profile_id: str, user_id: str, role: str, available: int, skills_json: str
) -> CrewMemberProfile:
    skills = []
    for values in json.loads(skills_json):
        skill = CrewSkill()
        skill.skill_name = SkillName(values["skill_name"])
        skill.value = values["value"]
        skills.append(skill)

    profile = CrewMemberProfile()
    profile.id = CrewMemberProfileId(profile_id)
    profile.user_id = UserId(user_id)
    profile.role = CrewRole(role)
    profile.available = bool(available)
    profile.skills = tuple(skills)
    return profile


def get_crew_profile(
    tx: Transaction, organization_id: OrganizationId, profile_id: CrewMemberProfileId
) -> CrewMemberProfile | None:
    row = tx.connection.execute(
        """
        SELECT profile.id, profile.user_id, profile.role, profile.available, profile.skills
        FROM crew_member_profiles AS profile
        JOIN users ON users.id = profile.user_id
        WHERE users.organization_id = ? AND profile.id = ?
        """,
        (organization_id, profile_id),
    ).fetchone()
    return _crew_profile_from_row(*row) if row is not None else None


def get_crew_profile_by_user(
    tx: Transaction, organization_id: OrganizationId, user_id: UserId
) -> CrewMemberProfile | None:
    row = tx.connection.execute(
        """
        SELECT profile.id, profile.user_id, profile.role, profile.available, profile.skills
        FROM crew_member_profiles AS profile
        JOIN users ON users.id = profile.user_id
        WHERE users.organization_id = ? AND profile.user_id = ?
        """,
        (organization_id, user_id),
    ).fetchone()
    return _crew_profile_from_row(*row) if row is not None else None


def list_crew_profiles(
    tx: Transaction, organization_id: OrganizationId
) -> list[CrewMemberProfile]:
    rows = tx.connection.execute(
        """
        SELECT profile.id, profile.user_id, profile.role, profile.available, profile.skills
        FROM crew_member_profiles AS profile
        JOIN users ON users.id = profile.user_id
        WHERE users.organization_id = ? AND users.disabled = 0
        ORDER BY profile.id
        """,
        (organization_id,),
    )
    return [_crew_profile_from_row(*row) for row in rows]


def update_crew_availability(
    tx: Transaction,
    organization_id: OrganizationId,
    profile_id: CrewMemberProfileId,
    available: bool,
) -> CrewMemberProfile:
    row = tx.connection.execute(
        """
        UPDATE crew_member_profiles SET available = ?
        WHERE id = ? AND EXISTS (
            SELECT 1 FROM users
            WHERE users.id = crew_member_profiles.user_id AND users.organization_id = ?
        )
        RETURNING id, user_id, role, available, skills
        """,
        (available, profile_id, organization_id),
    ).fetchone()
    if row is None:
        raise LookupError("Crew profile not found in organization")
    return _crew_profile_from_row(*row)


def create_mission(
    tx: Transaction,
    organization_id: OrganizationId,
    mission_lead_id: UserId,
    positions: tuple[PositionRequirements, ...],
) -> Mission:
    positions_json = json.dumps([
        {
            "id": str(uuid4()),
            "role": position.role,
            "min_skills": [
                {"skill_name": skill.skill_name, "min_value": skill.min_value}
                for skill in position.min_skills
            ],
        }
        for position in positions
    ])
    row = tx.connection.execute(
        """
        INSERT INTO missions (id, organization_id, mission_lead_id, state, positions)
        VALUES (?, ?, ?, 'created', ?)
        RETURNING id, organization_id, mission_lead_id, state, approval_step, positions, rejected_at_index
        """,
        (str(uuid4()), organization_id, mission_lead_id, positions_json),
    ).fetchone()
    return _mission_from_row(*row)


def get_mission(
    tx: Transaction, organization_id: OrganizationId, mission_id: MissionId
) -> Mission | None:
    row = tx.connection.execute(
        """
        SELECT id, organization_id, mission_lead_id, state, approval_step, positions, rejected_at_index
        FROM missions WHERE organization_id = ? AND id = ?
        """,
        (organization_id, mission_id),
    ).fetchone()
    return _mission_from_row(*row) if row is not None else None


def list_missions(
    tx: Transaction,
    organization_id: OrganizationId,
    *,
    mission_lead_id: UserId | None = None,
    states: tuple[MissionState, ...] | None = None,
) -> list[Mission]:
    serialized_states = json.dumps(states) if states is not None else None
    rows = tx.connection.execute(
        """
        SELECT id, organization_id, mission_lead_id, state, approval_step, positions, rejected_at_index
        FROM missions
        WHERE organization_id = ?
          AND (? IS NULL OR mission_lead_id = ?)
          AND (? IS NULL OR state IN (SELECT value FROM json_each(?)))
        ORDER BY id
        """,
        (organization_id, mission_lead_id, mission_lead_id, serialized_states, serialized_states),
    )
    return [_mission_from_row(*row) for row in rows]


def _mission_from_row(
    mission_id: str,
    organization_id: str,
    lead_id: str,
    state: MissionState,
    approval_step: str | None,
    positions_json: str,
    rejected_at_index: int | None,
) -> Mission:
    mission = Mission()
    mission.id = MissionId(mission_id)
    mission.organization_id = OrganizationId(organization_id)
    mission.mission_lead_id = UserId(lead_id)
    mission.state = state
    mission.approval_step = ApprovalStep(approval_step) if approval_step is not None else None
    mission.positions = tuple(_position_from_json(values) for values in json.loads(positions_json))
    mission.rejected_at_index = rejected_at_index
    return mission


def _position_from_json(values: dict) -> MissionPosition:
    position = MissionPosition()
    position.id = PositionId(values["id"])
    position.role = CrewRole(values["role"])
    requirements = []
    for requirement in values["min_skills"]:
        skill = MinimumSkill()
        skill.skill_name = SkillName(requirement["skill_name"])
        skill.min_value = requirement["min_value"]
        requirements.append(skill)
    position.min_skills = tuple(requirements)
    return position


def update_mission_status(
    tx: Transaction,
    organization_id: OrganizationId,
    mission_id: MissionId,
    state: MissionState,
    approval_step: ApprovalStep | None,
    *,
    rejected_at_index: int | None = None,
) -> Mission:
    row = tx.connection.execute(
        """
        UPDATE missions SET state = ?, approval_step = ?, rejected_at_index = ?
        WHERE organization_id = ? AND id = ?
        RETURNING id, organization_id, mission_lead_id, state, approval_step, positions, rejected_at_index
        """,
        (state, approval_step, rejected_at_index, organization_id, mission_id),
    ).fetchone()
    if row is None:
        raise LookupError("Mission not found in organization")
    return _mission_from_row(*row)


def create_assignment(
    tx: Transaction,
    organization_id: OrganizationId,
    mission_id: MissionId,
    position_id: PositionId,
    crew_member_profile_id: CrewMemberProfileId,
) -> Assignment:
    tx.connection.execute(
        """UPDATE assignments SET state = 'cancelled'
           WHERE mission_id = (SELECT id FROM missions WHERE id = ? AND organization_id = ?)
             AND crew_member_profile_id = ? AND state = 'created' AND expires_at <= unixepoch()""",
        (mission_id, organization_id, crew_member_profile_id),
    )
    row = tx.connection.execute(
        """
        INSERT INTO assignments (id, mission_id, position_id, crew_member_profile_id, state)
        SELECT ?, id, ?, ?, 'created' FROM missions WHERE id = ? AND organization_id = ?
        RETURNING id, mission_id, position_id, crew_member_profile_id, state
        """,
        (str(uuid4()), position_id, crew_member_profile_id, mission_id, organization_id),
    ).fetchone()
    if row is None:
        raise LookupError("Mission not found in organization")
    return _assignment_from_row(*row)


def _assignment_from_row(
    assignment_id: str, mission_id: str, position_id: str, profile_id: str, state: AssignmentState
) -> Assignment:
    assignment = Assignment()
    assignment.id = AssignmentId(assignment_id)
    assignment.mission_id = MissionId(mission_id)
    assignment.position_id = PositionId(position_id)
    assignment.crew_member_profile_id = CrewMemberProfileId(profile_id)
    assignment.state = state
    return assignment


def get_assignment(
    tx: Transaction, organization_id: OrganizationId, assignment_id: AssignmentId
) -> Assignment | None:
    row = tx.connection.execute(
        """
        SELECT assignment.id, assignment.mission_id, assignment.position_id,
               assignment.crew_member_profile_id, assignment.state
        FROM assignment_status AS assignment
        JOIN missions AS mission ON mission.id = assignment.mission_id
        WHERE mission.organization_id = ? AND assignment.id = ?
        """,
        (organization_id, assignment_id),
    ).fetchone()
    return _assignment_from_row(*row) if row is not None else None


def list_assignments(
    tx: Transaction,
    organization_id: OrganizationId,
    *,
    mission_id: MissionId | None = None,
    crew_member_profile_id: CrewMemberProfileId | None = None,
    states: tuple[AssignmentState, ...] | None = None,
) -> list[Assignment]:
    conditions = ["mission.organization_id = ?"]
    parameters: list[str] = [organization_id]
    if mission_id is not None:
        conditions.append("assignment.mission_id = ?")
        parameters.append(mission_id)
    if crew_member_profile_id is not None:
        conditions.append("assignment.crew_member_profile_id = ?")
        parameters.append(crew_member_profile_id)
    if states is not None:
        conditions.append("assignment.state IN (SELECT value FROM json_each(?))")
        parameters.append(json.dumps(states))
    rows = tx.connection.execute(
        f"""
        SELECT assignment.id, assignment.mission_id, assignment.position_id,
               assignment.crew_member_profile_id, assignment.state
        FROM assignment_status AS assignment
        JOIN missions AS mission ON mission.id = assignment.mission_id
        WHERE {" AND ".join(conditions)}
        ORDER BY assignment.id
        """,
        parameters,
    )
    return [_assignment_from_row(*row) for row in rows]


def list_crew_user_assignments(
    tx: Transaction,
    organization_id: OrganizationId,
    user_id: UserId,
    *,
    state: AssignmentState | None = None,
) -> list[Assignment]:
    rows = tx.connection.execute(
        """
        SELECT assignment.id, assignment.mission_id, assignment.position_id,
               assignment.crew_member_profile_id, assignment.state
        FROM crew_member_profiles AS profile
        JOIN assignment_status AS assignment ON assignment.crew_member_profile_id = profile.id
        JOIN missions AS mission ON mission.id = assignment.mission_id
        WHERE profile.user_id = ? AND mission.organization_id = ?
          AND (? IS NULL OR assignment.state = ?)
        ORDER BY assignment.id
        """,
        (user_id, organization_id, state, state),
    )
    return [_assignment_from_row(*row) for row in rows]


def update_assignment_state(
    tx: Transaction,
    organization_id: OrganizationId,
    assignment_id: AssignmentId,
    state: AssignmentState,
) -> Assignment | None:
    row = tx.connection.execute(
        """
        UPDATE assignments SET state = ?
        WHERE id = ?
          AND (? = 'cancelled' OR state <> 'created' OR expires_at > unixepoch())
          AND EXISTS (
            SELECT 1 FROM missions
            WHERE missions.id = assignments.mission_id AND missions.organization_id = ?
        )
        RETURNING id, mission_id, position_id, crew_member_profile_id, state
        """,
        (state, assignment_id, state, organization_id),
    ).fetchone()
    return _assignment_from_row(*row) if row is not None else None


def cancel_mission_assignments(
    tx: Transaction,
    organization_id: OrganizationId,
    mission_id: MissionId,
    *,
    states: tuple[AssignmentState, ...] | None = None,
) -> None:
    serialized_states = json.dumps(states) if states is not None else None
    tx.connection.execute(
        """
        UPDATE assignments SET state = 'cancelled'
        WHERE mission_id = (SELECT id FROM missions WHERE id = ? AND organization_id = ?)
          AND (? IS NULL OR state IN (SELECT value FROM json_each(?)))
        """,
        (mission_id, organization_id, serialized_states, serialized_states),
    )
