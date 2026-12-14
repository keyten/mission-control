"""Persistence interfaces for the Mission Control prototype."""

from typing import NewType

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

PasswordHash = NewType("PasswordHash", str)


class StoredCredentials:
    user: User
    password_hash: PasswordHash


class Transaction:
    def __enter__(self) -> "Transaction":
        ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: object | None,
    ) -> None:
        ...


def initialize(database_path: str) -> None:
    ...


def transaction(*, write: bool = False) -> Transaction:
    ...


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
