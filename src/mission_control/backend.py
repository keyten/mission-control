"""Token-first Python API for Mission Control. All operations are stubs."""

from typing import NewType

from .db import PasswordHash, Transaction
from .models import (
    Assignment,
    AssignmentId,
    AssignmentState,
    CrewCandidate,
    CrewMemberProfile,
    CrewMemberProfileId,
    CrewRole,
    CrewSkill,
    Mission,
    MissionId,
    MissionRecommendation,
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

AccessToken = NewType("AccessToken", str)


class BackendError(Exception):
    """Base error for the module API."""


class AuthenticationError(BackendError):
    """The credentials or access token are invalid."""


class AuthorizationError(BackendError):
    """The authenticated user lacks the required role or membership."""


class NotFoundError(BackendError):
    """The requested resource is absent from the caller's permitted scope."""


class ValidationError(BackendError):
    """The supplied data violates the operation's input requirements."""


class ConflictError(BackendError):
    """The current state prevents the requested operation."""


# Auth and account provisioning


class AuthContext:
    user_id: UserId
    organization_id: OrganizationId
    role: UserRole


def signup_director(
    username: str, password: str, settings: OrganizationSettings
) -> AccessToken:
    # Validate the credentials, crew size, roles, integer skill ranges, and ordered approval steps.
    # Hash the password and create the organization and its sole director in one transaction.
    # Issue a token for the new director after the transaction commits.
    ...


def signin(username: str, password: str) -> AccessToken:
    # Look up the account by its globally unique username.
    # Verify the password and reject invalid credentials with AuthenticationError.
    # Issue a token for the authenticated user.
    ...


def _hash_password(password: str) -> PasswordHash:
    # Produce a salted password hash suitable for storage.
    ...


def _verify_password(password: str, password_hash: PasswordHash) -> bool:
    # Check the supplied password against the stored hash and return whether it matches.
    ...


def _issue_token(user: User) -> AccessToken:
    # Sign a JWT containing the user ID, organization ID, role, and expiry.
    ...


def _authenticate(token: AccessToken) -> AuthContext:
    # Verify the JWT signature, expiry, and required claims.
    # Look up the user in the claimed organization and verify their role against the stored account.
    # Return the verified user, role, and organization as an AuthContext.
    ...


def _current_auth() -> AuthContext:
    # Read the verified context bound to the current call by the role decorator.
    # Raise AuthenticationError if the call has no authorization context.
    ...


class _RequireRole:
    def __init__(self, *allowed_roles: UserRole) -> None:
        # Retain the roles allowed to call methods in the feature group.
        ...

    def __call__[Features](self, features: type[Features]) -> type[Features]:
        # Wrap every public operation in the group while preserving its token-first signature.
        # Authenticate the token and require an allowed role and verified organization membership.
        # Bind that organization to the call. All resource lookups use the bound organization.
        # Call the operation and clear the context on success or error.
        return features  # Keep the signature scaffold importable until wrapping is implemented.


@_RequireRole("director", "mission_lead", "crew_member")
class _OrganizationFeatures:
    @staticmethod
    def get_organization(token: AccessToken) -> Organization:
        # Load and return the organization identified by the verified context.
        ...


@_RequireRole("director")
class _DirectorFeatures:
    @staticmethod
    def create_mission_lead(token: AccessToken, username: str, password: str) -> User:
        # Validate the new credentials, require a unique username, and hash the password.
        # Create and return a mission lead account in the director's organization.
        ...

    @staticmethod
    def create_crew_member(token: AccessToken, username: str, password: str) -> User:
        # Validate the new credentials, require a unique username, and hash the password.
        # Create and return a crew member account in the director's organization.
        ...

    @staticmethod
    def list_users(token: AccessToken, *, role: UserRole | None = None) -> list[User]:
        # Return users in the director's organization, optionally filtered by role.
        ...

    @staticmethod
    def list_organization_missions(
        token: AccessToken, *, state: MissionState | None = None
    ) -> list[Mission]:
        # Return missions in the director's organization, optionally filtered by state.
        ...

    @staticmethod
    def get_organization_mission(token: AccessToken, mission_id: MissionId) -> Mission:
        # Fetch the mission in the director's organization or raise NotFoundError.
        ...

    @staticmethod
    def list_organization_mission_assignments(
        token: AccessToken, mission_id: MissionId
    ) -> list[Assignment]:
        # Require the mission to exist in the director's organization.
        # Return the mission's assignments.
        ...

    @staticmethod
    def approve_mission(token: AccessToken, mission_id: MissionId) -> Mission:
        # In a write transaction, fetch the mission in the director's organization.
        # Require pending_approval and read the configured order of approval steps.
        # Advance from the base approval or current step to the next configured step, if any.
        # Otherwise mark the mission approved and clear its approval step.
        # Persist and return the updated mission.
        ...

    @staticmethod
    def reject_mission(token: AccessToken, mission_id: MissionId) -> Mission:
        # In a write transaction, fetch the mission in the director's organization.
        # Require pending_approval, mark the mission rejected, and clear its approval step.
        # Cancel all mission assignments to release any accepted crew members.
        # Return the updated mission after the changes commit together.
        ...


def _get_owned_mission(tx: Transaction, auth: AuthContext, mission_id: MissionId) -> Mission:
    # Look up the mission in the caller's organization and confirm the caller is its mission lead.
    # Return the mission or raise NotFoundError if either check fails.
    ...


@_RequireRole("mission_lead")
class _MissionLeadFeatures:
    @staticmethod
    def create_mission(
        token: AccessToken, positions: tuple[PositionRequirements, ...]
    ) -> Mission:
        # Load the organization settings for the caller.
        # Validate the configured crew size, role names, and integer minimum skills of each position.
        # Create a mission and its position IDs in state created, owned by the caller.
        ...

    @staticmethod
    def list_missions(token: AccessToken, *, state: MissionState | None = None) -> list[Mission]:
        # Return the caller's missions in their organization, optionally filtered by state.
        ...

    @staticmethod
    def get_mission(token: AccessToken, mission_id: MissionId) -> Mission:
        # Return the requested mission after checking organization and mission lead ownership.
        ...

    @staticmethod
    def list_mission_assignments(token: AccessToken, mission_id: MissionId) -> list[Assignment]:
        # Require the caller to own the mission in their organization.
        # Return all assignments for its positions.
        ...

    @staticmethod
    def list_eligible_crew(
        token: AccessToken, mission_id: MissionId, position_id: PositionId
    ) -> list[CrewCandidate]:
        # Require an owned mission in a staffing state and an unfilled position in that mission.
        # Find available crew in the organization whose role and skills meet the requirements.
        # Exclude crew with an accepted assignment or any assignment for this mission.
        # Return the eligible crew profiles with their usernames for manual selection.
        ...

    @staticmethod
    def recommend_crew(token: AccessToken, mission_id: MissionId) -> MissionRecommendation | None:
        # Require an owned mission in created or pending_assignments.
        # Read one snapshot of all staffable missions, crew profiles, and assignments in the organization.
        # Keep only unfilled positions and carry each crew member's availability, pending and accepted
        # commitments, and declined mission IDs into the matcher inputs.
        # Run the matcher across the organization to maximize fully staffed missions.
        # Require eligible crew with no pending or accepted commitments and no prior decline for the mission.
        # Return the complete recommendation for the requested mission, or None if no plan includes it.
        ...

    @staticmethod
    def send_assignment(
        token: AccessToken,
        mission_id: MissionId,
        position_id: PositionId,
        crew_member_profile_id: CrewMemberProfileId,
    ) -> Assignment:
        # In a write transaction, require an owned mission in a staffing state and its unfilled position.
        # Load the target profile in the same organization and verify availability, role, and skills.
        # Reject crew already committed to an accepted assignment or previously invited to this mission.
        # Create the assignment in state created. If every position has been sent an assignment,
        # advance the mission from created to pending_assignments without reverting on later declines.
        # Commit and return the assignment.
        ...


def _get_own_assignment(
    tx: Transaction, auth: AuthContext, assignment_id: AssignmentId
) -> Assignment:
    # Load the caller's crew profile and the assignment in the verified organization.
    # Return the assignment only if it belongs to that profile, otherwise raise NotFoundError.
    ...


@_RequireRole("crew_member")
class _CrewMemberFeatures:
    @staticmethod
    def create_crew_profile(
        token: AccessToken,
        role: CrewRole,
        skills: tuple[CrewSkill, ...],
        *,
        available: bool,
    ) -> CrewMemberProfile:
        # Require the caller to have no existing profile.
        # Validate the chosen role and integer skill values against the organization settings.
        # Store and return the profile with its permanent role and skills and its initial availability.
        ...

    @staticmethod
    def get_crew_profile(token: AccessToken) -> CrewMemberProfile | None:
        # Look up and return the caller's profile in the organization, or None before setup.
        ...

    @staticmethod
    def set_availability(token: AccessToken, available: bool) -> CrewMemberProfile:
        # In a write transaction, load the caller's profile and check for accepted assignments.
        # Reject the update if any accepted assignment exists, otherwise save and return the profile.
        ...

    @staticmethod
    def list_assignments(
        token: AccessToken, *, state: AssignmentState | None = None
    ) -> list[Assignment]:
        # Find the caller's profile in their organization and return an empty list before setup.
        # Return only assignments addressed to that profile, optionally filtered by state.
        ...

    @staticmethod
    def get_assigned_mission(token: AccessToken, assignment_id: AssignmentId) -> Mission:
        # Require the assignment to belong to the caller's profile in their organization.
        # Return the mission referenced by that assignment.
        ...

    @staticmethod
    def accept_assignment(token: AccessToken, assignment_id: AssignmentId) -> Assignment:
        # In a write transaction, recheck assignment ownership, an open invitation, and staffing state.
        # Require the caller to be available with no other accepted assignment and the position to be free.
        # Mark the assignment accepted. If every position is now accepted, enter pending_approval,
        # start at the base approval step, and cancel all outstanding invitations for the mission.
        # Commit those changes together and return the accepted assignment.
        ...

    @staticmethod
    def reject_assignment(token: AccessToken, assignment_id: AssignmentId) -> Assignment:
        # In a write transaction, fetch the caller's assignment and require a mission in a staffing state.
        # Allow rejection of a created assignment, or an accepted one while the mission is pending_assignments.
        # Mark the assignment rejected so matching excludes the crew member for this mission.
        # Commit and return the updated assignment.
        ...


# Export protected functions through their decorated groups to keep a flat module API.
get_organization = _OrganizationFeatures.get_organization

create_mission_lead = _DirectorFeatures.create_mission_lead
create_crew_member = _DirectorFeatures.create_crew_member
list_users = _DirectorFeatures.list_users
list_organization_missions = _DirectorFeatures.list_organization_missions
get_organization_mission = _DirectorFeatures.get_organization_mission
list_organization_mission_assignments = _DirectorFeatures.list_organization_mission_assignments
approve_mission = _DirectorFeatures.approve_mission
reject_mission = _DirectorFeatures.reject_mission

create_mission = _MissionLeadFeatures.create_mission
list_missions = _MissionLeadFeatures.list_missions
get_mission = _MissionLeadFeatures.get_mission
list_mission_assignments = _MissionLeadFeatures.list_mission_assignments
list_eligible_crew = _MissionLeadFeatures.list_eligible_crew
recommend_crew = _MissionLeadFeatures.recommend_crew
send_assignment = _MissionLeadFeatures.send_assignment

create_crew_profile = _CrewMemberFeatures.create_crew_profile
get_crew_profile = _CrewMemberFeatures.get_crew_profile
set_availability = _CrewMemberFeatures.set_availability
list_assignments = _CrewMemberFeatures.list_assignments
get_assigned_mission = _CrewMemberFeatures.get_assigned_mission
accept_assignment = _CrewMemberFeatures.accept_assignment
reject_assignment = _CrewMemberFeatures.reject_assignment
