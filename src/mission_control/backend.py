"""Token-first Python API for Mission Control."""

import os
from collections import defaultdict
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

from . import auto_matcher, db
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
    MissionPosition,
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
_MAX_PENDING_INVITATIONS_PER_POSITION = 10
_USER_ROLES = ("director", "mission_lead", "crew_member")
_STAFFING_STATES: tuple[MissionState, ...] = ("created", "pending_assignments")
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
    session_id: str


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
    _jwt_signing_key()
    password_hash = _hash_password(password)
    with db.transaction(write=True) as tx:
        _require_available_username(tx, username)
        organization = db.create_organization(tx, settings)
        user = db.create_user(tx, organization.id, "director", username, password_hash)
        return _start_session(tx, user)


def signin(username: str, password: str) -> TokenPair:
    if not _is_text(username) or not _is_text(password):
        raise AuthenticationError("Invalid username or password")
    with db.transaction() as tx:
        credentials = db.get_credentials(tx, username)
    # Keep the password verification workload even when the account is absent.
    password_hash = credentials.password_hash if credentials else _DUMMY_PASSWORD_HASH
    if not _verify_password(password, password_hash) or credentials is None or credentials.user.disabled:
        raise AuthenticationError("Invalid username or password")
    with db.transaction(write=True) as tx:
        user = db.get_user(tx, credentials.user.organization_id, credentials.user.id)
        if user is None or user.disabled:
            raise AuthenticationError("Invalid username or password")
        return _start_session(tx, user)


def refresh_access_token(refresh_token: RefreshToken) -> TokenPair:
    """Consume a refresh token and issue its replacement with fresh access."""
    claims = _decode_token(refresh_token, "refresh")
    with db.transaction(write=True) as tx:
        user, (refresh_id, expires_at) = _require_token_session(tx, claims)
        if claims["jti"] == refresh_id:
            next_refresh_id = str(uuid4())
            tokens = _issue_token_pair(user, claims["sid"], next_refresh_id, expires_at)
            db.rotate_auth_session(tx, claims["sid"], user.id, next_refresh_id)
            return tokens
        db.revoke_auth_session(tx, claims["sid"], user.id)
    raise AuthenticationError("Refresh token was already used. Sign in again")


def revoke_session(refresh_token: RefreshToken) -> None:
    """End the session associated with a signed refresh token, even after rotation."""
    claims = _decode_token(refresh_token, "refresh")
    with db.transaction(write=True) as tx:
        db.revoke_auth_session(tx, claims["sid"], UserId(claims["sub"]))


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


def _encode_token(
    user: User, token_type: Literal["access", "refresh"], session_id: str, token_id: str,
    expires_at: int,
) -> str:
    return jwt.encode(
        {
            "sub": user.id,
            "organization_id": user.organization_id,
            "role": user.role,
            "token_type": token_type,
            "iat": datetime.now(UTC),
            "exp": expires_at,
            "sid": session_id,
            "jti": token_id,
        },
        _jwt_signing_key(),
        algorithm=_JWT_ALGORITHM,
    )


def _start_session(tx: Transaction, user: User) -> TokenPair:
    session_id = str(uuid4())
    refresh_id = str(uuid4())
    expires_at = int((datetime.now(UTC) + _REFRESH_TOKEN_LIFETIME).timestamp())
    tokens = _issue_token_pair(user, session_id, refresh_id, expires_at)
    db.create_auth_session(tx, session_id, user.id, refresh_id, expires_at)
    return tokens


def _issue_token_pair(user: User, session_id: str, refresh_id: str, expires_at: int) -> TokenPair:
    access_expiry = min(expires_at, int((datetime.now(UTC) + _ACCESS_TOKEN_LIFETIME).timestamp()))
    return TokenPair(
        AccessToken(_encode_token(user, "access", session_id, str(uuid4()), access_expiry)),
        RefreshToken(_encode_token(user, "refresh", session_id, refresh_id, expires_at)),
        session_id,
    )


def _decode_token(token: str, token_type: Literal["access", "refresh"]) -> dict:
    key = _jwt_signing_key()
    try:
        claims = jwt.decode(
            token,
            key,
            algorithms=[_JWT_ALGORITHM],
            options={
                "require": ["sub", "organization_id", "role", "token_type", "exp", "sid", "jti"]
            },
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
        or not _is_text(claims["sid"])
        or not _is_text(claims["jti"])
    ):
        raise AuthenticationError("Invalid token claims")

    return claims


def _require_token_session(tx: Transaction, claims: dict) -> tuple[User, tuple[str, int]]:
    user_id = UserId(claims["sub"])
    organization_id = OrganizationId(claims["organization_id"])
    user = db.get_user(tx, organization_id, user_id)
    if (
        user is None
        or user.disabled
        or (user.id, user.organization_id, user.role) != (user_id, organization_id, claims["role"])
    ):
        raise AuthenticationError("Token does not match the current account")
    session = db.get_auth_session(tx, claims["sid"], user_id)
    if session is None:
        raise AuthenticationError("Session has expired or been revoked")
    return user, session


def get_current_user(token: AccessToken) -> User:
    """Return the account represented by a verified access token."""
    claims = _decode_token(token, "access")
    with db.transaction() as tx:
        user, _ = _require_token_session(tx, claims)
        return user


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


def _require_organization(tx: Transaction, organization_id: OrganizationId) -> Organization:
    organization = db.get_organization(tx, organization_id)
    if organization is None:
        raise NotFoundError("Organization not found")
    return organization


def _require_mission(
    tx: Transaction, organization_id: OrganizationId, mission_id: MissionId
) -> Mission:
    mission = db.get_mission(tx, organization_id, mission_id)
    if mission is None:
        raise NotFoundError("Mission not found")
    return mission


def _require_pending_approval(mission: Mission) -> None:
    if mission.state != "pending_approval":
        raise ConflictError("Mission is not pending approval")


def _require_staffing(mission: Mission) -> None:
    if mission.state not in _STAFFING_STATES:
        raise ConflictError("Mission is no longer accepting crew assignments")


def _validate_crew_role(settings: OrganizationSettings, role: object) -> None:
    if not isinstance(role, str) or role not in settings.crew_roles:
        raise ValidationError("Crew role is not defined by the organization")


def _skill_bounds(settings: OrganizationSettings) -> dict[str, tuple[int, int]]:
    return {skill.name: (skill.min_value, skill.max_value) for skill in settings.available_skills}


def _validate_skill_values(
    skills: object,
    bounds: dict[str, tuple[int, int]],
    value_attribute: Literal["value", "min_value"],
) -> None:
    if not isinstance(skills, (tuple, list)):
        raise ValidationError("Skills must be a sequence")
    seen: set[str] = set()
    for skill in skills:
        name = getattr(skill, "skill_name", None)
        if not isinstance(name, str) or name not in bounds:
            raise ValidationError("Skill is not defined by the organization")
        if name in seen:
            raise ValidationError("Skill names must be distinct")
        seen.add(name)
        minimum, maximum = bounds[name]
        value = getattr(skill, value_attribute, None)
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValidationError(
                f"Skill {name!r} must be an integer between {minimum} and {maximum}"
            )


def _validate_availability(available: bool) -> None:
    if type(available) is not bool:
        raise ValidationError("Availability must be a boolean")


@_RequireRole("director", "mission_lead", "crew_member")
class _OrganizationFeatures:
    @staticmethod
    def get_organization(token: AccessToken) -> Organization:
        with db.transaction() as tx:
            return _require_organization(tx, _current_auth().organization_id)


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
    def set_user_disabled(token: AccessToken, user_id: UserId, *, disabled: bool) -> User:
        organization_id = _current_auth().organization_id
        if type(disabled) is not bool:
            raise ValidationError("Disabled must be a boolean")
        with db.transaction(write=True) as tx:
            user = db.get_user(tx, organization_id, user_id)
            if user is None:
                raise NotFoundError("Account not found")
            if user.role == "director":
                raise ConflictError("The organization director cannot be disabled")
            return db.set_user_disabled(tx, user, disabled)

    @staticmethod
    def list_organization_missions(
        token: AccessToken, *, state: MissionState | None = None
    ) -> list[Mission]:
        with db.transaction() as tx:
            return db.list_missions(
                tx, _current_auth().organization_id, states=(state,) if state is not None else None
            )

    @staticmethod
    def get_organization_mission(token: AccessToken, mission_id: MissionId) -> Mission:
        with db.transaction() as tx:
            return _require_mission(tx, _current_auth().organization_id, mission_id)

    @staticmethod
    def list_organization_mission_assignments(
        token: AccessToken, mission_id: MissionId
    ) -> list[Assignment]:
        organization_id = _current_auth().organization_id
        with db.transaction() as tx:
            mission = _require_mission(tx, organization_id, mission_id)
            return db.list_assignments(tx, organization_id, mission_id=mission.id)

    @staticmethod
    def approve_mission(token: AccessToken, mission_id: MissionId, target_index: int) -> Mission:
        """Advance to a zero-based configured step or len(steps) for final approval."""
        organization_id = _current_auth().organization_id
        with db.transaction(write=True) as tx:
            mission = _require_mission(tx, organization_id, mission_id)
            settings = _require_organization(tx, organization_id).settings
            steps = settings.approval_steps
            if type(target_index) is not int or not 0 <= target_index <= len(steps):
                raise ValidationError("Invalid approval step index")
            if mission.state == "approved" and target_index == len(steps):
                return mission
            _require_pending_approval(mission)
            next_index = mission.next_approval_index(settings)
            if target_index == next_index - 1:
                return mission
            if target_index != next_index:
                raise ConflictError("Only the next approval step can be requested")
            if target_index < len(steps):
                return db.update_mission_status(
                    tx, organization_id, mission.id, "pending_approval", steps[target_index]
                )
            return db.update_mission_status(tx, organization_id, mission.id, "approved", None)

    @staticmethod
    def reject_mission(token: AccessToken, mission_id: MissionId, expected_index: int) -> Mission:
        organization_id = _current_auth().organization_id
        with db.transaction(write=True) as tx:
            mission = _require_mission(tx, organization_id, mission_id)
            settings = _require_organization(tx, organization_id).settings
            if type(expected_index) is not int or not 0 <= expected_index <= len(settings.approval_steps):
                raise ValidationError("Invalid approval step index")
            if mission.state == "rejected" and mission.rejected_at_index == expected_index:
                return mission
            _require_pending_approval(mission)
            if expected_index != mission.next_approval_index(settings):
                raise ConflictError("The approval step has changed. Review the mission again")
            rejected = db.update_mission_status(
                tx, organization_id, mission.id, "rejected", None, rejected_at_index=expected_index
            )
            db.cancel_mission_assignments(tx, organization_id, mission.id)
            return rejected


def _get_owned_mission(tx: Transaction, auth: AuthContext, mission_id: MissionId) -> Mission:
    mission = _require_mission(tx, auth.organization_id, mission_id)
    if mission.mission_lead_id != auth.user_id:
        raise NotFoundError("Mission not found")
    return mission


def _require_open_position(
    mission: Mission, position_id: PositionId, assignments: list[Assignment]
) -> MissionPosition:
    position = next(
        (position for position in mission.positions if position.id == position_id), None
    )
    if position is None:
        raise NotFoundError("Position not found")
    if any(
        assignment.position_id == position_id and assignment.state == "accepted"
        for assignment in assignments
    ):
        raise ConflictError("Mission position is already staffed")
    return position


def _meets_position_requirements(profile: CrewMemberProfile, position: MissionPosition) -> bool:
    if profile.role != position.role:
        return False
    skills = {skill.skill_name: skill.value for skill in profile.skills}
    return all(
        skill.skill_name in skills and skills[skill.skill_name] >= skill.min_value
        for skill in position.min_skills
    )


def _has_accepted_assignment(
    tx: Transaction, organization_id: OrganizationId, profile_id: CrewMemberProfileId
) -> bool:
    assignments = db.list_assignments(
        tx, organization_id, crew_member_profile_id=profile_id, states=("accepted",)
    )
    return bool(assignments)


def _matcher_inputs(
    missions: list[Mission], profiles: list[CrewMemberProfile], assignments: list[Assignment]
) -> tuple[tuple[auto_matcher.MatchMission, ...], tuple[auto_matcher.MatchCrewMember, ...]]:
    staffing_mission_ids = {mission.id for mission in missions}
    filled_positions: set[PositionId] = set()
    accepted_profiles: set[CrewMemberProfileId] = set()
    pending_positions: defaultdict[CrewMemberProfileId, dict[MissionId, PositionId]] = (
        defaultdict(dict)
    )
    declines: defaultdict[CrewMemberProfileId, set[MissionId]] = defaultdict(set)
    for assignment in assignments:
        if assignment.state == "accepted":
            filled_positions.add(assignment.position_id)
            accepted_profiles.add(assignment.crew_member_profile_id)
        elif assignment.state == "created" and assignment.mission_id in staffing_mission_ids:
            pending_positions[assignment.crew_member_profile_id][assignment.mission_id] = (
                assignment.position_id
            )
        elif assignment.state == "rejected" and assignment.mission_id in staffing_mission_ids:
            declines[assignment.crew_member_profile_id].add(assignment.mission_id)

    open_missions = []
    for mission in missions:
        open_positions = tuple(
            position for position in mission.positions if position.id not in filled_positions
        )
        if open_positions:
            entry = auto_matcher.MatchMission()
            entry.mission_id = mission.id
            entry.open_positions = open_positions
            open_missions.append(entry)

    open_mission_ids = {mission.mission_id for mission in open_missions}
    crew_members = []
    for profile in profiles:
        member = auto_matcher.MatchCrewMember()
        member.profile = profile
        member.has_accepted_assignment = profile.id in accepted_profiles
        member.pending_positions = pending_positions.get(profile.id, {})
        member.declined_mission_ids = frozenset(declines.get(profile.id, ())) & open_mission_ids
        crew_members.append(member)
    return tuple(open_missions), tuple(crew_members)


@_RequireRole("mission_lead")
class _MissionLeadFeatures:
    @staticmethod
    def create_mission(
        token: AccessToken, positions: tuple[PositionRequirements, ...]
    ) -> Mission:
        auth = _current_auth()
        with db.transaction(write=True) as tx:
            settings = _require_organization(tx, auth.organization_id).settings
            if not isinstance(positions, (tuple, list)) or len(positions) != settings.crew_size:
                raise ValidationError(
                    "Mission position count must match the organization crew size"
                )
            bounds = _skill_bounds(settings)
            for position in positions:
                _validate_crew_role(settings, getattr(position, "role", None))
                _validate_skill_values(getattr(position, "min_skills", None), bounds, "min_value")
            return db.create_mission(tx, auth.organization_id, auth.user_id, tuple(positions))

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
        with db.transaction() as tx:
            return _get_owned_mission(tx, _current_auth(), mission_id)

    @staticmethod
    def list_mission_assignments(token: AccessToken, mission_id: MissionId) -> list[Assignment]:
        auth = _current_auth()
        with db.transaction() as tx:
            mission = _get_owned_mission(tx, auth, mission_id)
            return db.list_assignments(tx, auth.organization_id, mission_id=mission.id)

    @staticmethod
    def list_eligible_crew(
        token: AccessToken, mission_id: MissionId, position_id: PositionId
    ) -> list[CrewCandidate]:
        auth = _current_auth()
        organization_id = auth.organization_id
        with db.transaction() as tx:
            mission = _get_owned_mission(tx, auth, mission_id)
            _require_staffing(mission)
            assignments = db.list_assignments(tx, organization_id, mission_id=mission.id)
            position = _require_open_position(mission, position_id, assignments)
            unavailable = {
                assignment.crew_member_profile_id
                for assignment in assignments if assignment.state != "cancelled"
            }
            unavailable.update(
                assignment.crew_member_profile_id
                for assignment in db.list_assignments(tx, organization_id, states=("accepted",))
            )
            profiles = db.list_crew_profiles(tx, organization_id)
            users = db.list_users(tx, organization_id, role="crew_member")

        eligible = {
            profile.user_id: profile
            for profile in profiles
            if profile.available
            and profile.id not in unavailable
            and _meets_position_requirements(profile, position)
        }
        candidates = []
        for user in users:
            if not user.disabled and user.id in eligible:
                candidate = CrewCandidate()
                candidate.profile = eligible[user.id]
                candidate.username = user.username
                candidates.append(candidate)
        return candidates

    @staticmethod
    def recommend_crew(token: AccessToken, mission_id: MissionId) -> MissionRecommendation | None:
        auth = _current_auth()
        organization_id = auth.organization_id
        with db.transaction() as tx:
            mission = _get_owned_mission(tx, auth, mission_id)
            _require_staffing(mission)
            missions = db.list_missions(tx, organization_id, states=_STAFFING_STATES)
            profiles = db.list_crew_profiles(tx, organization_id)
            assignments = db.list_assignments(
                tx, organization_id, states=("created", "accepted", "rejected")
            )

        # The solver can run after the SQLite read transaction closes.
        open_missions, crew_members = _matcher_inputs(missions, profiles, assignments)
        if not open_missions:
            return None
        recommendations = auto_matcher.match(open_missions, crew_members)
        return next((item for item in recommendations if item.mission_id == mission.id), None)

    @staticmethod
    def send_assignment(
        token: AccessToken,
        mission_id: MissionId,
        position_id: PositionId,
        crew_member_profile_id: CrewMemberProfileId,
    ) -> Assignment:
        auth = _current_auth()
        organization_id = auth.organization_id
        with db.transaction(write=True) as tx:
            mission = _get_owned_mission(tx, auth, mission_id)
            _require_staffing(mission)
            assignments = db.list_assignments(tx, organization_id, mission_id=mission.id)
            position = _require_open_position(mission, position_id, assignments)
            profile = db.get_crew_profile(tx, organization_id, crew_member_profile_id)
            if profile is None:
                raise NotFoundError("Crew profile not found")
            if any(
                assignment.crew_member_profile_id == profile.id and assignment.state != "cancelled"
                for assignment in assignments
            ):
                raise ConflictError("Crew member already received an assignment for this mission")
            user = db.get_user(tx, organization_id, profile.user_id)
            if user is None or user.disabled or not profile.available or _has_accepted_assignment(
                tx, organization_id, profile.id
            ):
                raise ConflictError("Crew member is unavailable for a new assignment")
            if not _meets_position_requirements(profile, position):
                raise ValidationError("Crew member does not meet the position requirements")
            pending_count = sum(
                assignment.position_id == position.id and assignment.state == "created"
                for assignment in assignments
            )
            if pending_count >= _MAX_PENDING_INVITATIONS_PER_POSITION:
                raise ConflictError("This position has too many pending invitations")

            invitation = db.create_assignment(
                tx, organization_id, mission.id, position.id, profile.id
            )
            if mission.state == "created":
                invited_positions = {assignment.position_id for assignment in assignments}
                invited_positions.add(position.id)
                if len(invited_positions) == len(mission.positions):
                    db.update_mission_status(
                        tx, organization_id, mission.id, "pending_assignments", None
                    )
            return invitation

    @staticmethod
    def withdraw_assignment(
        token: AccessToken, mission_id: MissionId, assignment_id: AssignmentId
    ) -> Assignment:
        auth = _current_auth()
        with db.transaction(write=True) as tx:
            mission = _get_owned_mission(tx, auth, mission_id)
            assignment = db.get_assignment(tx, auth.organization_id, assignment_id)
            if assignment is None or assignment.mission_id != mission.id:
                raise NotFoundError("Assignment not found")
            if assignment.state == "cancelled":
                return assignment
            _require_staffing(mission)
            if assignment.state != "created":
                raise ConflictError("Only pending invitations can be withdrawn")
            return _update_assignment(tx, auth.organization_id, assignment.id, "cancelled")


def _get_own_assignment(
    tx: Transaction, auth: AuthContext, assignment_id: AssignmentId
) -> Assignment:
    assignment = db.get_assignment(tx, auth.organization_id, assignment_id)
    profile = db.get_crew_profile_by_user(tx, auth.organization_id, auth.user_id)
    if assignment is None or profile is None or assignment.crew_member_profile_id != profile.id:
        raise NotFoundError("Assignment not found")
    return assignment


def _require_own_profile(tx: Transaction, auth: AuthContext) -> CrewMemberProfile:
    profile = db.get_crew_profile_by_user(tx, auth.organization_id, auth.user_id)
    if profile is None:
        raise NotFoundError("Crew profile not found")
    return profile


def _update_assignment(
    tx: Transaction, organization_id: OrganizationId, assignment_id: AssignmentId,
    state: AssignmentState,
) -> Assignment:
    assignment = db.update_assignment_state(tx, organization_id, assignment_id, state)
    if assignment is None:
        raise ConflictError("Assignment is no longer open")
    return assignment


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
        auth = _current_auth()
        organization_id = auth.organization_id
        _validate_availability(available)
        with db.transaction(write=True) as tx:
            if db.get_crew_profile_by_user(tx, organization_id, auth.user_id) is not None:
                raise ConflictError("Crew profile already exists")
            settings = _require_organization(tx, organization_id).settings
            _validate_crew_role(settings, role)
            _validate_skill_values(skills, _skill_bounds(settings), "value")
            return db.create_crew_profile(
                tx, organization_id, auth.user_id, role, tuple(skills), available
            )

    @staticmethod
    def get_crew_profile(token: AccessToken) -> CrewMemberProfile | None:
        auth = _current_auth()
        with db.transaction() as tx:
            return db.get_crew_profile_by_user(tx, auth.organization_id, auth.user_id)

    @staticmethod
    def set_availability(token: AccessToken, available: bool) -> CrewMemberProfile:
        auth = _current_auth()
        _validate_availability(available)
        with db.transaction(write=True) as tx:
            profile = _require_own_profile(tx, auth)
            if _has_accepted_assignment(tx, auth.organization_id, profile.id):
                raise ConflictError("Cannot change availability with an accepted assignment")
            return db.update_crew_availability(tx, auth.organization_id, profile.id, available)

    @staticmethod
    def list_assignments(
        token: AccessToken, *, state: AssignmentState | None = None
    ) -> list[Assignment]:
        auth = _current_auth()
        with db.transaction() as tx:
            return db.list_crew_user_assignments(tx, auth.organization_id, auth.user_id, state=state)

    @staticmethod
    def get_assigned_mission(token: AccessToken, assignment_id: AssignmentId) -> Mission:
        auth = _current_auth()
        with db.transaction() as tx:
            assignment = _get_own_assignment(tx, auth, assignment_id)
            return _require_mission(tx, auth.organization_id, assignment.mission_id)

    @staticmethod
    def accept_assignment(token: AccessToken, assignment_id: AssignmentId) -> Assignment:
        auth = _current_auth()
        organization_id = auth.organization_id
        with db.transaction(write=True) as tx:
            assignment = _get_own_assignment(tx, auth, assignment_id)
            if assignment.state != "created":
                raise ConflictError("Assignment is no longer open")
            mission = _require_mission(tx, organization_id, assignment.mission_id)
            _require_staffing(mission)
            profile = _require_own_profile(tx, auth)
            if not profile.available or _has_accepted_assignment(tx, organization_id, profile.id):
                raise ConflictError("Crew member is unavailable to accept this assignment")

            staffed = db.list_assignments(
                tx, organization_id, mission_id=mission.id, states=("accepted",)
            )
            _require_open_position(mission, assignment.position_id, staffed)
            accepted = _update_assignment(tx, organization_id, assignment.id, "accepted")
            if len(staffed) + 1 == len(mission.positions):
                db.update_mission_status(tx, organization_id, mission.id, "pending_approval", None)
                db.cancel_mission_assignments(tx, organization_id, mission.id, states=("created",))
            return accepted

    @staticmethod
    def reject_assignment(token: AccessToken, assignment_id: AssignmentId) -> Assignment:
        auth = _current_auth()
        organization_id = auth.organization_id
        with db.transaction(write=True) as tx:
            assignment = _get_own_assignment(tx, auth, assignment_id)
            mission = _require_mission(tx, organization_id, assignment.mission_id)
            _require_staffing(mission)
            can_rescind = assignment.state == "accepted" and mission.state == "pending_assignments"
            if assignment.state != "created" and not can_rescind:
                raise ConflictError("Assignment cannot be declined in its current state")
            return _update_assignment(tx, organization_id, assignment.id, "rejected")


# Export protected functions through their decorated groups to keep a flat module API.
get_organization = _OrganizationFeatures.get_organization

create_mission_lead = _DirectorFeatures.create_mission_lead
create_crew_member = _DirectorFeatures.create_crew_member
list_users = _DirectorFeatures.list_users
set_user_disabled = _DirectorFeatures.set_user_disabled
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
withdraw_assignment = _MissionLeadFeatures.withdraw_assignment

create_crew_profile = _CrewMemberFeatures.create_crew_profile
get_crew_profile = _CrewMemberFeatures.get_crew_profile
set_availability = _CrewMemberFeatures.set_availability
list_assignments = _CrewMemberFeatures.list_assignments
get_assigned_mission = _CrewMemberFeatures.get_assigned_mission
accept_assignment = _CrewMemberFeatures.accept_assignment
reject_assignment = _CrewMemberFeatures.reject_assignment
