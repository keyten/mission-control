"""Run the installed CLI with a real backend and isolated SQLite files."""

import json
import os
import subprocess
import sysconfig
from dataclasses import dataclass
from pathlib import Path

import jwt
import pytest

from mission_control import backend, db
from mission_control.cli_session import SESSION_PATH_ENV
from mission_control.models import CrewMemberProfile, Mission, PositionRequirements

_PASSWORD = "test-flight-password"
_SIGNING_KEY = "mission-control-cli-test-only-signing-key"
_CLI = Path(sysconfig.get_path("scripts")) / (
    "mission-control.exe" if os.name == "nt" else "mission-control"
)


@pytest.fixture
def cli_database(tmp_path, monkeypatch):
    database = tmp_path / "cli.sqlite3"
    session = tmp_path / "session.sqlite3"
    monkeypatch.setenv(db.DATABASE_PATH_ENV, str(database))
    monkeypatch.setenv(backend.JWT_SECRET_ENV, _SIGNING_KEY)
    monkeypatch.setenv(SESSION_PATH_ENV, str(session))
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
    monkeypatch.setenv("COLUMNS", "120")
    monkeypatch.setenv("NO_COLOR", "1")
    imports = tmp_path / "test-imports"
    imports.mkdir()
    (imports / "sitecustomize.py").write_text("""
import os
from pathlib import Path
from mission_control import cli_session

class TestVault:
    def get_password(self, service, name):
        path = self.path()
        return path.read_text(encoding="utf-8") if path.exists() else None

    def set_password(self, service, name, value):
        self.path().write_text(value, encoding="utf-8")

    def delete_password(self, service, name):
        self.path().unlink()

    def path(self):
        return Path(os.environ[cli_session.SESSION_PATH_ENV]).with_suffix(".test-vault.json")

cli_session._system_keyring = TestVault
""", encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(imports), prepend=os.pathsep)
    db.initialize()
    return session


def _run_cli(*answers: str) -> str:
    result = subprocess.run(
        [_CLI],
        input="\n".join(answers) + "\n",
        capture_output=True,
        encoding="utf-8",
        timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert _PASSWORD not in result.stdout + result.stderr
    return result.stdout


def _signup(
    username: str, *actions: str, crew_size: str = "1", roles: str = "pilot", steps: str = "review"
) -> str:
    return _run_cli(
        "2", username, _PASSWORD, _PASSWORD,
        crew_size, roles, steps, "navigation", "0", "5", "",
        *actions, "0",
    )


def _saved_tokens(session: Path) -> tuple[str, str] | None:
    path = session.with_suffix(".test-vault.json")
    if path.exists():
        access, refresh, _ = json.loads(path.read_text(encoding="utf-8"))
        return access, refresh
    return None


def _expire_saved_token(session: Path, which: str) -> None:
    path = session.with_suffix(".test-vault.json")
    tokens = json.loads(path.read_text(encoding="utf-8"))
    slot = 0 if which == "access" else 1
    expired = jwt.decode(tokens[slot], _SIGNING_KEY, algorithms=["HS256"])
    expired["exp"] = 0
    tokens[slot] = jwt.encode(expired, _SIGNING_KEY, algorithm="HS256")
    path.write_text(json.dumps(tokens), encoding="utf-8")


def test_signup_signin_and_signout_across_processes(cli_database):
    session = cli_database
    output = _signup("flight-director", "1")
    assert "flight-director  |  Director" in output
    assert "navigation (0 to 5)" in output
    access, refresh = _saved_tokens(session)
    user = backend.get_current_user(backend.AccessToken(access))
    assert user.username == "flight-director"
    assert jwt.decode(refresh, _SIGNING_KEY, algorithms=["HS256"])["token_type"] == "refresh"
    with db.transaction() as tx:
        credentials = db.get_credentials(tx, "flight-director")
        assert credentials is not None and credentials.password_hash != _PASSWORD

    restored = _run_cli("6", "0")
    assert "flight-director  |  Director" in restored
    assert "Signed out." in restored
    assert _saved_tokens(session) is None
    assert access.encode() not in session.read_bytes()
    assert refresh.encode() not in session.read_bytes()
    with pytest.raises(backend.AuthenticationError):
        backend.get_current_user(backend.AccessToken(access))
    with pytest.raises(backend.AuthenticationError):
        backend.refresh_access_token(backend.RefreshToken(refresh))

    denied = _run_cli("1", "flight-director", "wrong password", "0")
    assert "Invalid username or password" in denied
    assert "Create mission lead" not in denied
    assert _saved_tokens(session) is None

    signed_in = _run_cli("1", "flight-director", _PASSWORD, "0")
    assert "flight-director  |  Director" in signed_in
    assert _saved_tokens(session) != (access, refresh)


def test_cli_refreshes_saved_access_and_recovers_from_expired_refresh(cli_database):
    session = cli_database
    _signup("flight-director")
    _expire_saved_token(session, "access")
    expired_access, refresh = _saved_tokens(session)

    output = _run_cli("1", "0")
    assert "flight-director  |  Director" in output
    assert "navigation (0 to 5)" in output
    renewed, saved_refresh = _saved_tokens(session)
    assert saved_refresh != refresh
    assert renewed != expired_access
    assert backend.get_current_user(backend.AccessToken(renewed)).username == "flight-director"

    _expire_saved_token(session, "access")
    _expire_saved_token(session, "refresh")
    expired = _run_cli("1", "flight-director", _PASSWORD, "0")
    assert "Your saved session expired or is no longer valid." in expired
    assert "flight-director  |  Director" in expired
    assert _saved_tokens(session)[1] != refresh


def _add_mission_and_assignment(tx, lead: str, crew: str, identifier: str) -> None:
    lead_user = db.get_credentials(tx, lead).user
    crew_user = db.get_credentials(tx, crew).user
    mission = f"{identifier}-mission"
    position = f"{identifier}-position"
    profile = f"{identifier}-profile"
    tx.connection.execute(
        "INSERT INTO missions (id, organization_id, mission_lead_id, state, approval_step, positions) "
        "VALUES (?, ?, ?, 'pending_assignments', NULL, json_array("
        "json_object('id', ?, 'role', 'pilot', 'min_skills', json_array())))",
        (mission, lead_user.organization_id, lead_user.id, position),
    )
    tx.connection.execute(
        "INSERT INTO crew_member_profiles VALUES (?, ?, 'pilot', 1, '[]')",
        (profile, crew_user.id),
    )
    tx.connection.execute(
        """INSERT INTO assignments (id, mission_id, position_id, crew_member_profile_id, state)
           VALUES (?, ?, ?, ?, 'created')""",
        (f"{identifier}-assignment", mission, position, profile),
    )


def test_role_menus_and_data_are_scoped_to_the_signed_in_account(cli_database):
    director = _signup(
        "flight-director",
        "2", "flight-lead", _PASSWORD, _PASSWORD,
        "2", "peer-lead", _PASSWORD, _PASSWORD,
        "3", "flight-crew", _PASSWORD, _PASSWORD,
        "3", "peer-crew", _PASSWORD, _PASSWORD,
        "6",
    )
    assert "Created mission lead flight-lead." in director
    assert "Created crew member flight-crew." in director

    _signup(
        "external-director",
        "2", "external-lead", _PASSWORD, _PASSWORD,
        "3", "external-crew", _PASSWORD, _PASSWORD,
        "6",
    )
    # Use recognizable fixtures to check which records each terminal can see.
    with db.transaction(write=True) as tx:
        _add_mission_and_assignment(tx, "flight-lead", "flight-crew", "flight")
        _add_mission_and_assignment(tx, "peer-lead", "peer-crew", "peer")
        _add_mission_and_assignment(tx, "external-lead", "external-crew", "external")

    director = _run_cli("1", "flight-director", _PASSWORD, "4", "0", "5", "0", "6", "0")
    assert "List organization users" in director
    assert "flight-lead" in director
    assert "peer-crew" in director
    assert "flight-mission" in director
    assert "peer-mission" in director
    assert "external-" not in director

    lead = _run_cli("1", "flight-lead", _PASSWORD, "5", "2", "1", "0", "0", "0")
    assert "flight-lead  |  Mission lead" in lead
    assert "List my missions" in lead
    assert "Choose one of the listed actions." in lead
    assert "flight-mission" in lead
    assert "peer-mission" not in lead
    assert "external-mission" not in lead
    assert "Create crew member" not in lead
    assert "Approve current step" not in lead
    assert "flight-assignment" in lead
    access, _ = _saved_tokens(cli_database)
    with pytest.raises(backend.AuthorizationError):
        backend.create_crew_member(access, "invalid-created-account", _PASSWORD)
    _run_cli("4", "0")

    crew = _run_cli("1", "flight-crew", _PASSWORD, "2", "1", "0", "0", "4", "0")
    assert "flight-crew  |  Crew member" in crew
    assert "List my assignments" in crew
    assert "flight-assignment" in crew
    assert "peer-assignment" not in crew
    assert "external-assignment" not in crew
    assert "List my missions" not in crew
    assert "Create mission lead" not in crew


@pytest.fixture
def cli_access_token(cli_database, tmp_path, monkeypatch):
    def sign_in(username: str) -> backend.AccessToken:
        session = tmp_path / f"{username}-session.sqlite3"
        with monkeypatch.context() as env:
            env.setenv(SESSION_PATH_ENV, str(session))
            output = _run_cli("1", username, _PASSWORD, "0")
        assert f"{username}  |  " in output
        tokens = _saved_tokens(session)
        assert tokens is not None
        return backend.AccessToken(tokens[0])

    return sign_in


@dataclass(frozen=True)
class _StaffingScenario:
    director: backend.AccessToken
    lead: backend.AccessToken
    crew: backend.AccessToken
    mission: Mission
    profile: CrewMemberProfile


@pytest.fixture
def create_staffing_scenario(cli_access_token):
    def create(name: str, *, director: backend.AccessToken | None = None) -> _StaffingScenario:
        if director is None:
            username = f"{name}-director"
            _signup(username, "6")
            director = cli_access_token(username)

        lead_user = backend.create_mission_lead(director, f"{name}-lead", _PASSWORD)
        lead = cli_access_token(lead_user.username)
        crew_user = backend.create_crew_member(director, f"{name}-crew", _PASSWORD)
        crew = cli_access_token(crew_user.username)
        position = PositionRequirements()
        position.role = "pilot"
        position.min_skills = ()
        mission = backend.create_mission(lead, (position,))
        profile = backend.create_crew_profile(crew, "pilot", (), available=True)
        return _StaffingScenario(director, lead, crew, mission, profile)

    return create


def test_cli_accounts_cannot_call_other_roles_operations(create_staffing_scenario):
    flight = create_staffing_scenario("flight")
    # The terminal only lists allowed actions. Use its session tokens at the backend boundary.
    for owner, operation, args in (
        (flight.director, backend.list_users, ()),
        (flight.director, backend.create_crew_member, ("unexpected-crew", _PASSWORD)),
        (flight.lead, backend.list_missions, ()),
        (flight.lead, backend.create_mission, (flight.mission.positions,)),
        (flight.crew, backend.get_crew_profile, ()),
        (flight.crew, backend.set_availability, (False,)),
    ):
        for caller in (flight.director, flight.lead, flight.crew):
            if caller != owner:
                with pytest.raises(backend.AuthorizationError):
                    operation(caller, *args)

    assert {user.username for user in backend.list_users(flight.director)} == {
        "flight-director", "flight-lead", "flight-crew",
    }
    assert [mission.id for mission in backend.list_missions(flight.lead)] == [flight.mission.id]
    assert backend.get_crew_profile(flight.crew).available


def test_cli_accounts_cannot_use_ids_of_peers_in_the_same_organization(create_staffing_scenario):
    flight = create_staffing_scenario("flight")
    peer = create_staffing_scenario("peer", director=flight.director)
    peer_position = peer.mission.positions[0].id
    invitation = backend.send_assignment(peer.lead, peer.mission.id, peer_position, peer.profile.id)
    assert backend.get_organization_mission(flight.director, peer.mission.id).id == peer.mission.id

    for operation in (backend.get_mission, backend.list_mission_assignments, backend.recommend_crew):
        with pytest.raises(backend.NotFoundError):
            operation(flight.lead, peer.mission.id)
    with pytest.raises(backend.NotFoundError):
        backend.list_eligible_crew(flight.lead, peer.mission.id, peer_position)
    with pytest.raises(backend.NotFoundError):
        backend.send_assignment(flight.lead, peer.mission.id, peer_position, flight.profile.id)

    for operation in (
        backend.get_assigned_mission, backend.accept_assignment, backend.reject_assignment,
    ):
        with pytest.raises(backend.NotFoundError):
            operation(flight.crew, invitation.id)

    assert backend.list_assignments(flight.crew) == []
    (saved,) = backend.list_mission_assignments(peer.lead, peer.mission.id)
    assert (saved.id, saved.state) == (invitation.id, "created")
    assert backend.get_assigned_mission(peer.crew, invitation.id).id == peer.mission.id
    assert backend.accept_assignment(peer.crew, invitation.id).state == "accepted"


def test_cli_accounts_cannot_use_known_ids_from_another_organization(create_staffing_scenario):
    flight = create_staffing_scenario("flight")
    foreign = create_staffing_scenario("foreign")
    local_position = flight.mission.positions[0].id
    foreign_position = foreign.mission.positions[0].id

    with pytest.raises(backend.NotFoundError):
        backend.get_mission(flight.lead, foreign.mission.id)
    with pytest.raises(backend.NotFoundError):
        backend.send_assignment(
            flight.lead, foreign.mission.id, foreign_position, foreign.profile.id
        )
    with pytest.raises(backend.NotFoundError):
        backend.list_eligible_crew(flight.lead, flight.mission.id, foreign_position)
    with pytest.raises(backend.NotFoundError):
        backend.send_assignment(flight.lead, flight.mission.id, local_position, foreign.profile.id)

    candidates = backend.list_eligible_crew(flight.lead, flight.mission.id, local_position)
    assert [candidate.profile.id for candidate in candidates] == [flight.profile.id]
    recommendation = backend.recommend_crew(flight.lead, flight.mission.id)
    assert recommendation is not None
    (pick,) = recommendation.positions
    assert pick.crew_member_profile_id == flight.profile.id
    backend.set_availability(flight.crew, False)
    assert backend.recommend_crew(flight.lead, flight.mission.id) is None
    assert backend.list_mission_assignments(flight.lead, flight.mission.id) == []
    assert backend.get_mission(flight.lead, flight.mission.id).state == "created"

    invitation = backend.send_assignment(
        foreign.lead, foreign.mission.id, foreign_position, foreign.profile.id
    )
    for operation in (
        backend.get_assigned_mission, backend.accept_assignment, backend.reject_assignment,
    ):
        with pytest.raises(backend.NotFoundError):
            operation(flight.crew, invitation.id)
    assert backend.accept_assignment(foreign.crew, invitation.id).state == "accepted"

    for operation in (
        backend.get_organization_mission, backend.list_organization_mission_assignments,
    ):
        with pytest.raises(backend.NotFoundError):
            operation(flight.director, foreign.mission.id)

    with pytest.raises(backend.NotFoundError):
        backend.approve_mission(flight.director, foreign.mission.id, 0)
    with pytest.raises(backend.NotFoundError):
        backend.reject_mission(flight.director, foreign.mission.id, 0)

    persisted = backend.get_organization_mission(foreign.director, foreign.mission.id)
    assert persisted.state == "pending_approval"
    (saved,) = backend.list_organization_mission_assignments(foreign.director, foreign.mission.id)
    assert (saved.id, saved.state) == (invitation.id, "accepted")


def test_cli_rejects_saved_tokens_in_the_wrong_slots(cli_database):
    session = cli_database
    output = _signup("flight-director")
    assert "flight-director  |  Director" in output

    path = session.with_suffix(".test-vault.json")
    access, refresh, session_id = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps((refresh, access, session_id)), encoding="utf-8")

    restored = _run_cli("0")
    assert "Your saved session expired or is no longer valid." in restored
    assert "Sign in" in restored
    assert "Create mission lead" not in restored
    assert _saved_tokens(session) is None


def test_cli_creates_and_staffs_mission_through_configured_approval_steps(cli_database):
    _signup(
        "director",
        "2", "lead", _PASSWORD, _PASSWORD,
        "3", "pilot-account", _PASSWORD, _PASSWORD,
        "3", "medic-account", _PASSWORD, _PASSWORD,
        "6",
        crew_size="2", roles="pilot,medic", steps="review,safety",
    )
    pilot = _run_cli(
        "1", "pilot-account", _PASSWORD,
        "3", "1", "1", "6", "5", "n", "y",  # Set up an initially unavailable pilot.
        "1", "0", "4", "0",                  # Make the pilot available and sign out.
    )
    assert "Enter a whole number within the displayed range." in pilot
    assert "Crew profile created." in pilot
    assert "You are now available." in pilot
    _run_cli("1", "medic-account", _PASSWORD, "3", "1", "2", "", "y", "y", "0", "4", "0")

    lead = _run_cli(
        "1", "lead", _PASSWORD,
        "3", "1", "3", "2", "", "y",  # Create a pilot position and a medic position.
        "2", "1", "1", "2", "1", "y",  # Open the mission and invite the medic manually.
        "2", "n",                      # Review the recommendation and return without sending.
        "2", "y",                      # Send the pilot invitation through Auto Matcher.
        "2",                          # Both recommendations now have pending invitations.
        "0", "2", "3", "0", "4", "0",  # Filter the mission list to Pending assignments.
    )
    assert "navigation >= 3" in lead
    assert "Auto Matcher recommendation" in lead
    assert "pilot-account" in lead and "medic-account" in lead
    assert "Invitation pending" in lead
    assert lead.count("Sent 1 of 1 recommended assignments.") == 1
    assert lead.count("Send new recommended assignments?") == 2
    assert "My missions (Pending assignments)" in lead

    for username in ("pilot-account", "medic-account"):
        crew = _run_cli(
            "1", username, _PASSWORD,
            "2", "1", "1", "y",  # Open and accept the invitation.
            "2", "3", "0",       # Filter to accepted assignments.
            "3", "0", "4", "0",  # Check availability lock and sign out.
        )
        assert "Assignment accepted." in crew
        assert "My assignments (Accepted)" in crew
        assert "Availability is locked while you have an accepted assignment." in crew

    director = _run_cli(
        "1", "director", _PASSWORD, "5", "1",
        "1", "y", "1", "y", "1", "y",   # Initial approval followed by review and safety.
        "0", "0", "0",
    )
    assert "Pending approval" not in director
    assert "pending_approval" not in director
    assert "Status  Initial approval" in director
    assert "Status  review" in director
    assert "Status  safety" in director
    assert "Approval recorded. Next step is review." in director
    assert "Approval recorded. Next step is safety." in director
    assert "Mission approved." in director
    director_token = backend.signin("director", _PASSWORD).access_token
    (mission,) = backend.list_organization_missions(director_token, state="approved")
    assert mission.approval_step is None
    assignments = backend.list_organization_mission_assignments(director_token, mission.id)
    assert [item.state for item in assignments] == ["accepted", "accepted"]


def test_cli_manual_staffing_decline_withdraw_and_reject_mission(cli_database):
    _signup("director", "6", crew_size="2", roles="pilot,medic")
    director_token = backend.signin("director", _PASSWORD).access_token
    backend.create_mission_lead(director_token, "lead", _PASSWORD)
    pilots = ("pilot-a", "pilot-b", "pilot-c")
    for username in (*pilots, "medic"):
        backend.create_crew_member(director_token, username, _PASSWORD)
        token = backend.signin(username, _PASSWORD).access_token
        backend.create_crew_profile(token, "medic" if username == "medic" else "pilot", (), available=True)

    lead = _run_cli(
        "1", "lead", _PASSWORD,
        "3", "1", "", "2", "", "y",  # Create a mission with two positions.
        "2", "1",                     # Open the mission.
        "1", "2", "1", "y",           # Invite the medic.
        "2", "n",                     # Review the recommendation with the pending medic invitation.
        "1", "1", "1", "y",           # Invite each pilot to the same position.
        "1", "1", "1", "y",
        "1", "1", "1", "y",
        "0", "0", "4", "0",
    )
    assert "Auto Matcher recommendation" in lead
    assert "Invitation pending" in lead
    assert "Eligible crew" in lead
    for username in (*pilots, "medic"):
        assert f"Sent assignment to {username}." in lead

    withdrawn = _run_cli(
        "1", "pilot-a", _PASSWORD, "2", "1", "1", "y", "1", "1", "y", "0", "4", "0"
    )
    assert "Withdraw acceptance" in withdrawn
    assert "Assignment declined." in withdrawn
    declined = _run_cli("1", "pilot-b", _PASSWORD, "2", "1", "2", "y", "0", "4", "0")
    assert "Decline assignment" in declined
    assert "Assignment declined." in declined
    for username in ("pilot-c", "medic"):
        accepted = _run_cli("1", username, _PASSWORD, "2", "1", "1", "y", "0", "4", "0")
        assert "Assignment accepted." in accepted

    director = _run_cli(
        "1", "director", _PASSWORD, "5", "1", "1", "y", "2", "y", "0", "0", "6", "0"
    )
    assert "Status  review" in director
    assert "Mission rejected and assignments cancelled." in director
    (mission,) = backend.list_organization_missions(director_token, state="rejected")
    assignments = backend.list_organization_mission_assignments(director_token, mission.id)
    assert [item.state for item in assignments] == ["cancelled"] * 4

    released = _run_cli("1", "pilot-c", _PASSWORD, "3", "1", "0", "4", "0")
    assert "You are now unavailable." in released
