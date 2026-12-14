"""Token-first Python API for Mission Control."""

import os
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import wraps
from hashlib import pbkdf2_hmac
from hmac import compare_digest
from secrets import token_bytes
from typing import Concatenate, Literal, NewType
from uuid import uuid4

import jwt

from . import db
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
RefreshToken = NewType("RefreshToken", str)
JWT_SECRET_ENV = "MISSION_CONTROL_JWT_SECRET"

_JWT_ALGORITHM = "HS256"
_ACCESS_TOKEN_LIFETIME = timedelta(minutes=15)
_REFRESH_TOKEN_LIFETIME = timedelta(days=7)
_USER_ROLES = ("director", "mission_lead", "crew_member")
_PASSWORD_ITERATIONS = 600_000
_PASSWORD_HASH_SCHEME = f"pbkdf2-sha256:{_PASSWORD_ITERATIONS}"
_PASSWORD_SALT_SIZE = 16
_PASSWORD_DIGEST_SIZE = 32
_DUMMY_PASSWORD_HASH = PasswordHash(
    f"{_PASSWORD_HASH_SCHEME}${bytes(_PASSWORD_SALT_SIZE).hex()}${bytes(_PASSWORD_DIGEST_SIZE).hex()}"
)


class BackendError(Exception):
    """Base error for the module API."""


class AuthenticationError(BackendError):
    """The credentials or token are invalid."""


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


@dataclass(frozen=True)
class TokenPair:
    access_token: AccessToken
    refresh_token: RefreshToken


_AUTH_CONTEXT: ContextVar[AuthContext | None] = ContextVar("auth_context", default=None)


def _is_text(value: object) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _validate_credentials(username: str, password: str) -> None:
    if not _is_text(username) or not _is_text(password):
        raise ValidationError("Username and password must be nonblank text")


def _validate_names(names: object, field: str) -> None:
    if not isinstance(names, (tuple, list)) or any(not _is_text(name) for name in names):
        raise ValidationError(f"{field} must be a sequence of nonblank names")
    if len(set(names)) != len(names):
        raise ValidationError(f"{field} must contain distinct names")


def _validate_organization_settings(settings: OrganizationSettings) -> None:
    crew_size = getattr(settings, "crew_size", None)
    if type(crew_size) is not int or not 0 < crew_size <= 2**63 - 1:
        raise ValidationError("Crew size must be a positive integer within SQLite's integer range")
    _validate_names(getattr(settings, "crew_roles", None), "Crew roles")
    _validate_names(getattr(settings, "approval_steps", None), "Approval steps")

    skills = getattr(settings, "available_skills", None)
    if not isinstance(skills, (tuple, list)):
        raise ValidationError("Available skills must be a sequence of skill definitions")
    _validate_names([getattr(skill, "name", None) for skill in skills], "Skill names")
    for skill in skills:
        minimum = getattr(skill, "min_value", None)
        maximum = getattr(skill, "max_value", None)
        if type(minimum) is not int or type(maximum) is not int or minimum > maximum:
            raise ValidationError("Skill bounds must be integers with minimum at most maximum")


def _require_available_username(tx: Transaction, username: str) -> None:
    if db.get_credentials(tx, username) is not None:
        raise ConflictError("Username is already registered")


def signup_director(
    username: str, password: str, settings: OrganizationSettings
) -> TokenPair:
    _validate_credentials(username, password)
    _validate_organization_settings(settings)
    _jwt_signing_key()  # Check configuration before committing the new account.
    password_hash = _hash_password(password)
    with db.transaction(write=True) as tx:
        _require_available_username(tx, username)
        organization = db.create_organization(tx, settings)
        user = db.create_user(tx, organization.id, "director", username, password_hash)
    return _issue_token_pair(user)


def signin(username: str, password: str) -> TokenPair:
    if not _is_text(username) or not _is_text(password):
        raise AuthenticationError("Invalid username or password")
    with db.transaction() as tx:
        credentials = db.get_credentials(tx, username)
    # Keep the password verification workload even when the account is absent.
    password_hash = credentials.password_hash if credentials else _DUMMY_PASSWORD_HASH
    if not _verify_password(password, password_hash) or credentials is None:
        raise AuthenticationError("Invalid username or password")
    return _issue_token_pair(credentials.user)


def refresh_access_token(refresh_token: RefreshToken) -> AccessToken:
    """Issue fresh access for the current account represented by a valid refresh token."""
    return _issue_token(_verify_token_account(refresh_token, "refresh"))


def _password_digest(password: str, salt: bytes) -> bytes:
    return pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _PASSWORD_ITERATIONS)


def _hash_password(password: str) -> PasswordHash:
    salt = token_bytes(_PASSWORD_SALT_SIZE)
    digest = _password_digest(password, salt)
    return PasswordHash(f"{_PASSWORD_HASH_SCHEME}${salt.hex()}${digest.hex()}")


def _verify_password(password: str, password_hash: PasswordHash) -> bool:
    try:
        scheme, salt_hex, digest_hex = password_hash.split("$")
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(digest_hex)
    except ValueError:
        return False
    if (
        scheme != _PASSWORD_HASH_SCHEME
        or len(salt) != _PASSWORD_SALT_SIZE
        or len(expected) != _PASSWORD_DIGEST_SIZE
    ):
        return False
    return compare_digest(_password_digest(password, salt), expected)


def _jwt_signing_key() -> bytes:
    secret = os.environ.get(JWT_SECRET_ENV, "")
    key = secret.encode("utf-8")
    if not secret.strip() or len(key) < 32:
        raise RuntimeError(f"Set {JWT_SECRET_ENV} to a secret of at least 32 bytes")
    return key


def _encode_token(user: User, token_type: Literal["access", "refresh"], lifetime: timedelta) -> str:
    now = datetime.now(UTC)
    return jwt.encode(
        {
            "sub": user.id,
            "organization_id": user.organization_id,
            "role": user.role,
            "token_type": token_type,
            "iat": now,
            "exp": now + lifetime,
            "jti": str(uuid4()),
        },
        _jwt_signing_key(),
        algorithm=_JWT_ALGORITHM,
    )


def _issue_token(user: User) -> AccessToken:
    return AccessToken(_encode_token(user, "access", _ACCESS_TOKEN_LIFETIME))


def _issue_token_pair(user: User) -> TokenPair:
    return TokenPair(
        _issue_token(user),
        RefreshToken(_encode_token(user, "refresh", _REFRESH_TOKEN_LIFETIME)),
    )


def _verify_token_account(token: str, token_type: Literal["access", "refresh"]) -> User:
    key = _jwt_signing_key()
    try:
        claims = jwt.decode(
            token,
            key,
            algorithms=[_JWT_ALGORITHM],
            options={"require": ["sub", "organization_id", "role", "token_type", "exp"]},
        )
    except (jwt.InvalidTokenError, TypeError, ValueError, OverflowError) as error:
        raise AuthenticationError("Invalid or expired token") from error

    user_id = claims["sub"]
    organization_id = claims["organization_id"]
    role = claims["role"]
    if (
        claims["token_type"] != token_type
        or type(claims["exp"]) not in (int, float)
        or not _is_text(user_id)
        or not _is_text(organization_id)
        or role not in _USER_ROLES
    ):
        raise AuthenticationError("Invalid token claims")

    with db.transaction() as tx:
        user = db.get_user(tx, OrganizationId(organization_id), UserId(user_id))
    if user is None or (user.id, user.organization_id, user.role) != (user_id, organization_id, role):
        raise AuthenticationError("Token does not match the current account")
    return user


def get_current_user(token: AccessToken) -> User:
    """Return the account represented by a verified access token."""
    return _verify_token_account(token, "access")


def _authenticate(token: AccessToken) -> AuthContext:
    user = get_current_user(token)
    context = AuthContext()
    context.user_id = user.id
    context.organization_id = user.organization_id
    context.role = user.role
    return context


def _current_auth() -> AuthContext:
    context = _AUTH_CONTEXT.get()
    if context is None:
        raise AuthenticationError("No authenticated call is active")
    return context


class _RequireRole:
    def __init__(self, *allowed_roles: UserRole) -> None:
        self._allowed_roles = frozenset(allowed_roles)

    def __call__[Features](self, features: type[Features]) -> type[Features]:
        for name, operation in vars(features).items():
            if not name.startswith("_") and isinstance(operation, staticmethod):
                setattr(features, name, staticmethod(self._protect(operation.__func__)))
        return features

    def _protect[**Parameters, Result](
        self, operation: Callable[Concatenate[AccessToken, Parameters], Result]
    ) -> Callable[Concatenate[AccessToken, Parameters], Result]:
        @wraps(operation)
        def protected(token: AccessToken, *args: Parameters.args, **kwargs: Parameters.kwargs) -> Result:
            context = _authenticate(token)
            if context.role not in self._allowed_roles:
                raise AuthorizationError("This account role cannot call the operation")
            previous = _AUTH_CONTEXT.set(context)
            try:
                return operation(token, *args, **kwargs)
            finally:
                _AUTH_CONTEXT.reset(previous)

        return protected


def _create_organization_account(username: str, password: str, role: UserRole) -> User:
    auth = _current_auth()
    _validate_credentials(username, password)
    password_hash = _hash_password(password)
    with db.transaction(write=True) as tx:
        _require_available_username(tx, username)
        return db.create_user(tx, auth.organization_id, role, username, password_hash)


@_RequireRole("director", "mission_lead", "crew_member")
class _OrganizationFeatures:
    @staticmethod
    def get_organization(token: AccessToken) -> Organization:
        with db.transaction() as tx:
            organization = db.get_organization(tx, _current_auth().organization_id)
        if organization is None:
            raise NotFoundError("Organization not found")
        return organization


@_RequireRole("director")
class _DirectorFeatures:
    @staticmethod
    def create_mission_lead(token: AccessToken, username: str, password: str) -> User:
        return _create_organization_account(username, password, "mission_lead")

    @staticmethod
    def create_crew_member(token: AccessToken, username: str, password: str) -> User:
        return _create_organization_account(username, password, "crew_member")

    @staticmethod
    def list_users(token: AccessToken, *, role: UserRole | None = None) -> list[User]:
        with db.transaction() as tx:
            return db.list_users(tx, _current_auth().organization_id, role=role)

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
        auth = _current_auth()
        with db.transaction() as tx:
            return db.list_missions(
                tx,
                auth.organization_id,
                mission_lead_id=auth.user_id,
                states=(state,) if state is not None else None,
            )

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
        auth = _current_auth()
        with db.transaction() as tx:
            return db.list_crew_user_assignments(tx, auth.organization_id, auth.user_id, state=state)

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
