"""Exercise the token-first backend API against a migrated SQLite file."""

from concurrent.futures import ThreadPoolExecutor
from functools import partial
from threading import Barrier

import pytest

from mission_control import backend, db
from mission_control.models import CrewSkill, MinimumSkill, PositionRequirements


def _skill(name, value):
    skill = CrewSkill()
    skill.skill_name = name
    skill.value = value
    return skill


def _position(role, **minimums):
    requirements = PositionRequirements()
    requirements.role = role
    skills = []
    for name, value in minimums.items():
        skill = MinimumSkill()
        skill.skill_name = name
        skill.min_value = value
        skills.append(skill)
    requirements.min_skills = tuple(skills)
    return requirements


def _mission_positions():
    return (_position("pilot", navigation=3), _position("medic", radio=2))


def _seat(mission, role):
    return next(position.id for position in mission.positions if position.role == role)


def _statuses(assignments):
    return {assignment.id: assignment.state for assignment in assignments}


@pytest.fixture
def director(create_organization):
    return create_organization("director").access_token


@pytest.fixture
def lead(director, create_account):
    return create_account(director, "lead", "mission_lead")


@pytest.fixture
def register_crew(create_account):
    def register(director_token, username, role, *, available=True, **skills):
        account = create_account(director_token, username, "crew_member")
        profile = backend.create_crew_profile(
            account.token,
            role,
            tuple(_skill(name, value) for name, value in skills.items()),
            available=available,
        )
        return account, profile

    return register


@pytest.fixture
def create_foreign_assignment(create_organization, create_account, register_crew):
    def create():
        director = create_organization("foreign-director", crew_size=1).access_token
        lead = create_account(director, "foreign-lead", "mission_lead")
        crew, profile = register_crew(director, "foreign-pilot", "pilot", navigation=5)
        mission = backend.create_mission(lead.token, (_position("pilot", navigation=3),))
        assignment = backend.send_assignment(
            lead.token, mission.id, _seat(mission, "pilot"), profile.id
        )
        return director, crew, mission, assignment

    return create


def test_signin_and_refresh_use_accounts_in_the_database(create_organization, create_account):
    signup = create_organization("training-director")
    signin = backend.signin("training-director", "director integration password")
    with pytest.raises(backend.AuthenticationError):
        backend.signin("training-director", "wrong password")
    with pytest.raises(backend.AuthenticationError):
        backend.get_current_user(signin.refresh_token)

    token = backend.refresh_access_token(signin.refresh_token).access_token
    director = backend.get_current_user(token)
    lead = create_account(token, "training-lead", "mission_lead")
    crew = create_account(signup.access_token, "training-crew", "crew_member")

    assert (director.username, director.role) == ("training-director", "director")
    assert (lead.user.role, crew.user.role) == ("mission_lead", "crew_member")
    assert lead.user.organization_id == crew.user.organization_id == director.organization_id
    for account in (lead, crew):
        current = backend.get_current_user(account.token)
        assert (current.id, current.username, current.role, current.organization_id) == (
            account.user.id, account.user.username, account.user.role, director.organization_id
        )


def test_replay_revokes_the_rotated_session_without_affecting_a_separate_login(create_organization):
    original = create_organization("session-director")
    separate = backend.signin("session-director", "director integration password")
    rotated = backend.refresh_access_token(original.refresh_token)
    assert backend.get_current_user(rotated.access_token).username == "session-director"
    with pytest.raises(backend.AuthenticationError, match="already used"):
        backend.refresh_access_token(original.refresh_token)
    for tokens in (original, rotated):
        with pytest.raises(backend.AuthenticationError):
            backend.get_current_user(tokens.access_token)
        with pytest.raises(backend.AuthenticationError):
            backend.refresh_access_token(tokens.refresh_token)
    backend.get_current_user(separate.access_token)


def test_revoking_with_previous_refresh_token_also_ends_the_current_session(create_organization):
    original = create_organization("session-director")
    rotated = backend.refresh_access_token(original.refresh_token)

    backend.revoke_session(original.refresh_token)
    backend.revoke_session(rotated.refresh_token)

    for tokens in (original, rotated):
        with pytest.raises(backend.AuthenticationError):
            backend.get_current_user(tokens.access_token)
        with pytest.raises(backend.AuthenticationError):
            backend.refresh_access_token(tokens.refresh_token)


def test_disabling_an_account_invalidates_all_its_sessions(director, create_account, create_organization):
    lead = create_account(director, "disabled-lead", "mission_lead")
    second = backend.signin("disabled-lead", "provisioned integration password")
    foreign = create_organization("other-director")
    with pytest.raises(backend.NotFoundError):
        backend.set_user_disabled(foreign.access_token, lead.user.id, disabled=True)
    with pytest.raises(backend.AuthorizationError):
        backend.set_user_disabled(lead.token, lead.user.id, disabled=True)

    assert backend.set_user_disabled(director, lead.user.id, disabled=True).disabled
    for token in (lead.token, second.access_token):
        with pytest.raises(backend.AuthenticationError):
            backend.get_current_user(token)
    with pytest.raises(backend.AuthenticationError):
        backend.refresh_access_token(second.refresh_token)
    with pytest.raises(backend.AuthenticationError):
        backend.signin("disabled-lead", "provisioned integration password")

    assert not backend.set_user_disabled(director, lead.user.id, disabled=False).disabled
    with pytest.raises(backend.AuthenticationError):
        backend.get_current_user(lead.token)
    backend.signin("disabled-lead", "provisioned integration password")


def test_director_lists_only_local_accounts_and_can_filter_by_role(
    director, lead, create_organization, create_account
):
    foreign_director = create_organization("foreign-director").access_token
    create_account(foreign_director, "foreign-crew", "crew_member")
    crew = create_account(director, "local-crew", "crew_member")

    assert {user.username for user in backend.list_users(director)} == {
        "director", "lead", "local-crew"
    }
    assert [user.id for user in backend.list_users(director, role="mission_lead")] == [lead.user.id]
    assert [user.id for user in backend.list_users(director, role="crew_member")] == [crew.user.id]
    for account in (lead, crew):
        with pytest.raises(backend.AuthorizationError):
            backend.list_users(account.token)


def test_organization_settings_and_skill_taxonomy_are_visible_to_its_roles(
    create_organization, create_account
):
    other_director = create_organization(
        "other-director", crew_size=1, skills={"navigation": (1, 10)}
    ).access_token
    director = create_organization(
        "director", crew_size=3, approval_steps=("review", "clearance")
    ).access_token
    lead = create_account(director, "lead", "mission_lead")
    crew = create_account(director, "crew", "crew_member")

    other_organization = backend.get_organization(other_director)
    assert other_organization.id != lead.user.organization_id
    assert other_organization.settings.crew_size == 1
    for token in (director, lead.token, crew.token):
        organization = backend.get_organization(token)
        assert organization.id == lead.user.organization_id == crew.user.organization_id
        settings = organization.settings
        assert settings.crew_size == 3
        assert set(settings.crew_roles) == {"pilot", "medic"}
        assert settings.approval_steps == ("review", "clearance")
        assert {
            (skill.name, skill.min_value, skill.max_value) for skill in settings.available_skills
        } == {
            ("navigation", 0, 5),
            ("radio", 1, 4),
        }


def test_crew_profile_round_trips_and_availability_can_change(director, create_account):
    crew = create_account(director, "pilot", "crew_member")
    assert backend.get_crew_profile(crew.token) is None
    assert backend.list_assignments(crew.token) == []

    profile = backend.create_crew_profile(
        crew.token, "pilot", (_skill("navigation", 0), _skill("radio", 4)), available=False
    )
    assert profile.user_id == crew.user.id
    assert profile.available is False
    assert backend.get_crew_profile(crew.token).id == profile.id

    with pytest.raises(backend.ConflictError):
        backend.create_crew_profile(crew.token, "medic", (_skill("navigation", 5),), available=True)

    updated = backend.set_availability(crew.token, True)
    assert (updated.id, updated.available) == (profile.id, True)
    persisted = backend.get_crew_profile(crew.token)
    assert (persisted.id, persisted.user_id, persisted.role) == (profile.id, crew.user.id, "pilot")
    assert persisted.available is True
    assert {(skill.skill_name, skill.value) for skill in persisted.skills} == {
        ("navigation", 0), ("radio", 4)
    }


@pytest.mark.parametrize(
    ("role", "skills"),
    [
        pytest.param("engineer", {"navigation": 3}, id="unknown-role"),
        pytest.param("pilot", {"medicine": 3}, id="unknown-skill"),
        pytest.param("pilot", {"navigation": -1}, id="below-minimum"),
        pytest.param("pilot", {"radio": 5}, id="above-maximum"),
        pytest.param("pilot", {"navigation": 3.5}, id="non-integer"),
    ],
)
def test_crew_profile_must_use_the_organization_taxonomy(director, create_account, role, skills):
    crew = create_account(director, "pilot", "crew_member")

    with pytest.raises(backend.ValidationError):
        backend.create_crew_profile(
            crew.token,
            role,
            tuple(_skill(name, value) for name, value in skills.items()),
            available=True,
        )
    assert backend.get_crew_profile(crew.token) is None


@pytest.mark.parametrize(
    "positions",
    [
        pytest.param((_position("pilot"),), id="wrong-crew-size"),
        pytest.param((_position("engineer"), _position("medic")), id="unknown-role"),
        pytest.param((_position("pilot", medicine=2), _position("medic")), id="unknown-skill"),
        pytest.param((_position("pilot", navigation=6), _position("medic")), id="above-maximum"),
        pytest.param((_position("pilot", radio=0), _position("medic")), id="below-minimum"),
        pytest.param((_position("pilot", navigation=2.5), _position("medic")), id="non-integer"),
    ],
)
def test_mission_requirements_must_use_the_organization_taxonomy(lead, positions):
    with pytest.raises(backend.ValidationError):
        backend.create_mission(lead.token, positions)
    assert backend.list_missions(lead.token) == []


def test_mission_moves_from_creation_through_staffing_to_director_approval(
    director, lead, register_crew
):
    pilot, pilot_profile = register_crew(director, "pilot", "pilot", navigation=3)
    medic, medic_profile = register_crew(director, "medic", "medic", radio=4)
    backup, backup_profile = register_crew(director, "backup", "pilot", navigation=5)
    mission = backend.create_mission(lead.token, _mission_positions())
    assert mission.organization_id == lead.user.organization_id
    assert mission.mission_lead_id == lead.user.id
    assert (mission.state, mission.approval_step) == ("created", None)
    assert len({position.id for position in mission.positions}) == 2
    assert {
        (position.role, tuple((skill.skill_name, skill.min_value) for skill in position.min_skills))
        for position in mission.positions
    } == {("pilot", (("navigation", 3),)), ("medic", (("radio", 2),))}
    with pytest.raises(backend.ConflictError):
        backend.approve_mission(director, mission.id, 0)

    pilot_seat = _seat(mission, "pilot")
    pilot_invite = backend.send_assignment(lead.token, mission.id, pilot_seat, pilot_profile.id)
    backup_invite = backend.send_assignment(lead.token, mission.id, pilot_seat, backup_profile.id)
    assert (pilot_invite.mission_id, pilot_invite.position_id) == (mission.id, pilot_seat)
    assert pilot_invite.crew_member_profile_id == pilot_profile.id
    assert pilot_invite.state == "created"
    assert backend.get_mission(lead.token, mission.id).state == "created"

    medic_invite = backend.send_assignment(
        lead.token, mission.id, _seat(mission, "medic"), medic_profile.id
    )
    assert backend.get_mission(lead.token, mission.id).state == "pending_assignments"
    assert _statuses(backend.list_assignments(pilot.token, state="created")) == {
        pilot_invite.id: "created"
    }
    assert backend.get_assigned_mission(pilot.token, pilot_invite.id).id == mission.id

    accepted = backend.accept_assignment(pilot.token, pilot_invite.id)
    assert (accepted.id, accepted.state) == (pilot_invite.id, "accepted")
    assert backend.get_mission(lead.token, mission.id).state == "pending_assignments"
    with pytest.raises(backend.ConflictError):
        backend.accept_assignment(backup.token, backup_invite.id)
    backend.accept_assignment(medic.token, medic_invite.id)
    pending = backend.get_organization_mission(director, mission.id)
    assert (pending.state, pending.approval_step) == ("pending_approval", None)
    expected_assignments = {
        pilot_invite.id: "accepted", medic_invite.id: "accepted", backup_invite.id: "cancelled"
    }
    lead_assignments = backend.list_mission_assignments(lead.token, mission.id)
    director_assignments = backend.list_organization_mission_assignments(director, mission.id)
    assert _statuses(lead_assignments) == _statuses(director_assignments) == expected_assignments
    with pytest.raises(backend.ConflictError):
        backend.accept_assignment(backup.token, backup_invite.id)
    with pytest.raises(backend.ConflictError):
        backend.reject_assignment(pilot.token, pilot_invite.id)
    with pytest.raises(backend.ConflictError):
        backend.set_availability(pilot.token, False)
    assert backend.get_crew_profile(pilot.token).available is True

    approved = backend.approve_mission(director, mission.id, 0)
    assert (approved.id, approved.state, approved.approval_step) == (mission.id, "approved", None)
    assert backend.get_mission(lead.token, mission.id).state == "approved"
    assert _statuses(backend.list_mission_assignments(lead.token, mission.id)) == (
        expected_assignments
    )
    assert [item.id for item in backend.list_missions(lead.token, state="approved")] == [mission.id]
    assert backend.list_organization_missions(director, state="pending_approval") == []
    assert backend.approve_mission(director, mission.id, 0).state == "approved"


@pytest.fixture
def staff_mission(create_organization, create_account, register_crew):
    def staff():
        director = create_organization(
            "director", crew_size=1, approval_steps=("technical", "safety", "budget")
        ).access_token
        lead = create_account(director, "lead", "mission_lead")
        pilot, profile = register_crew(director, "pilot", "pilot")
        mission = backend.create_mission(lead.token, (_position("pilot"),))
        seat = _seat(mission, "pilot")
        invite = backend.send_assignment(lead.token, mission.id, seat, profile.id)
        backend.accept_assignment(pilot.token, invite.id)
        return director, lead, pilot, mission, invite

    return staff


def test_director_must_complete_each_configured_approval_step_in_order(staff_mission):
    director, lead, _, mission, _ = staff_mission()
    initial = backend.get_mission(lead.token, mission.id)
    assert (initial.state, initial.approval_step) == ("pending_approval", None)

    for index, step in enumerate(("technical", "safety", "budget")):
        advanced = backend.approve_mission(director, mission.id, index)
        retry = backend.approve_mission(director, mission.id, index)
        assert (retry.state, retry.approval_step) == ("pending_approval", step)
        assert (advanced.id, advanced.state, advanced.approval_step) == (
            mission.id, "pending_approval", step
        )
        persisted = backend.get_mission(lead.token, mission.id)
        assert (persisted.state, persisted.approval_step) == ("pending_approval", step)
        assert backend.list_missions(lead.token, state="approved") == []

    approved = backend.approve_mission(director, mission.id, 3)
    assert backend.approve_mission(director, mission.id, 3).state == "approved"
    with pytest.raises(backend.ConflictError):
        backend.approve_mission(director, mission.id, 0)
    assert (approved.state, approved.approval_step) == ("approved", None)
    persisted = backend.get_mission(lead.token, mission.id)
    assert (persisted.state, persisted.approval_step) == ("approved", None)


def test_approval_rejects_invalid_skipped_and_stale_targets(staff_mission):
    director, lead, _, mission, _ = staff_mission()
    for invalid in (-1, 4, False, 0.0, "0", None):
        with pytest.raises(backend.ValidationError):
            backend.approve_mission(director, mission.id, invalid)
    for skipped in (1, 3):
        with pytest.raises(backend.ConflictError):
            backend.approve_mission(director, mission.id, skipped)
    assert backend.get_mission(lead.token, mission.id).approval_step is None

    backend.approve_mission(director, mission.id, 0)
    backend.approve_mission(director, mission.id, 1)
    with pytest.raises(backend.ConflictError):
        backend.approve_mission(director, mission.id, 0)
    assert backend.get_mission(lead.token, mission.id).approval_step == "safety"


def test_director_can_reject_during_review_and_release_accepted_crew(staff_mission):
    director, lead, pilot, mission, invite = staff_mission()
    assert backend.approve_mission(director, mission.id, 0).approval_step == "technical"

    with pytest.raises(backend.ConflictError, match="approval step has changed"):
        backend.reject_mission(director, mission.id, 0)
    assert backend.get_organization_mission(director, mission.id).approval_step == "technical"

    rejected = backend.reject_mission(director, mission.id, 1)
    assert backend.reject_mission(director, mission.id, 1).state == "rejected"
    with pytest.raises(backend.ConflictError):
        backend.reject_mission(director, mission.id, 0)

    assert (rejected.id, rejected.state, rejected.approval_step) == (mission.id, "rejected", None)
    persisted = backend.get_mission(lead.token, mission.id)
    assert (persisted.state, persisted.approval_step) == ("rejected", None)
    assert _statuses(backend.list_assignments(pilot.token, state="cancelled")) == {
        invite.id: "cancelled"
    }
    assert backend.set_availability(pilot.token, False).available is False
    with pytest.raises(backend.ConflictError):
        backend.approve_mission(director, mission.id, 0)


def test_mission_lead_cannot_approve_or_reject_their_own_staffed_mission(staff_mission):
    director, lead, _, mission, _ = staff_mission()

    for decide, args in ((backend.approve_mission, (0,)), (backend.reject_mission, (0,))):
        with pytest.raises(backend.AuthorizationError):
            decide(lead.token, mission.id, *args)

    persisted = backend.get_organization_mission(director, mission.id)
    assert (persisted.state, persisted.approval_step) == ("pending_approval", None)


def test_crew_can_decline_or_rescind_while_mission_is_still_staffing(
    director, lead, register_crew
):
    pilot, pilot_profile = register_crew(director, "pilot", "pilot", navigation=3)
    backup, backup_profile = register_crew(director, "backup", "pilot", navigation=4)
    medic, medic_profile = register_crew(director, "medic", "medic", radio=2)
    _, replacement = register_crew(director, "replacement", "pilot", navigation=3)
    mission = backend.create_mission(lead.token, _mission_positions())
    seat = _seat(mission, "pilot")
    first = backend.send_assignment(lead.token, mission.id, seat, pilot_profile.id)
    second = backend.send_assignment(lead.token, mission.id, seat, backup_profile.id)
    backend.send_assignment(lead.token, mission.id, _seat(mission, "medic"), medic_profile.id)

    with pytest.raises(backend.NotFoundError):
        backend.reject_assignment(medic.token, first.id)
    declined = backend.reject_assignment(pilot.token, first.id)
    assert (declined.id, declined.state) == (first.id, "rejected")
    assert backend.get_mission(lead.token, mission.id).state == "pending_assignments"

    assert backend.accept_assignment(backup.token, second.id).state == "accepted"
    assert backend.reject_assignment(backup.token, second.id).state == "rejected"
    assert _statuses(backend.list_assignments(backup.token, state="rejected")) == {
        second.id: "rejected"
    }
    assert backend.list_assignments(backup.token, state="accepted") == []
    assert backend.get_mission(lead.token, mission.id).state == "pending_assignments"
    assert [
        (candidate.profile.id, candidate.username)
        for candidate in backend.list_eligible_crew(lead.token, mission.id, seat)
    ] == [(replacement.id, "replacement")]
    with pytest.raises(backend.ConflictError):
        backend.send_assignment(lead.token, mission.id, seat, pilot_profile.id)


def test_manual_eligibility_checks_role_skills_availability_and_commitments(
    director, lead, register_crew
):
    _, eligible = register_crew(director, "eligible", "pilot", navigation=3, radio=2)
    _, invited = register_crew(director, "invited", "pilot", navigation=5, radio=4)
    busy, busy_profile = register_crew(director, "busy", "pilot", navigation=5, radio=4)
    register_crew(director, "wrong-role", "medic", navigation=5, radio=4)
    register_crew(director, "below-minimum", "pilot", navigation=5, radio=1)
    register_crew(director, "missing-skill", "pilot", navigation=5)
    register_crew(director, "unavailable", "pilot", available=False, navigation=5, radio=4)
    other = backend.create_mission(lead.token, _mission_positions())
    commitment = backend.send_assignment(
        lead.token, other.id, _seat(other, "pilot"), busy_profile.id
    )
    backend.accept_assignment(busy.token, commitment.id)

    mission = backend.create_mission(
        lead.token, (_position("pilot", navigation=3, radio=2), _position("medic"))
    )
    seat = _seat(mission, "pilot")
    backend.send_assignment(lead.token, mission.id, seat, invited.id)

    candidates = backend.list_eligible_crew(lead.token, mission.id, seat)
    assert [(candidate.profile.id, candidate.username) for candidate in candidates] == [
        (eligible.id, "eligible")
    ]


def test_mission_lead_can_get_a_recommendation_from_the_real_matcher(
    create_organization, create_account, register_crew
):
    director = create_organization("director", crew_size=1).access_token
    lead = create_account(director, "lead", "mission_lead")
    _, profile = register_crew(director, "pilot", "pilot", navigation=3)
    mission = backend.create_mission(lead.token, (_position("pilot", navigation=3),))

    recommendation = backend.recommend_crew(lead.token, mission.id)

    assert recommendation.mission_id == mission.id
    position, = recommendation.positions
    assert (position.position_id, position.crew_member_profile_id) == (
        _seat(mission, "pilot"), profile.id
    )
    assert backend.list_mission_assignments(lead.token, mission.id) == []


@pytest.mark.parametrize("close_by", ["withdrawal", "expiry"])
def test_closed_invitation_releases_capacity_and_can_be_replaced(
    director, lead, register_crew, create_account, monkeypatch, close_by
):
    monkeypatch.setattr(backend, "_MAX_PENDING_INVITATIONS_PER_POSITION", 1)
    crew, profile = register_crew(director, "crew-to-invite", "pilot", navigation=3)
    _, other_profile = register_crew(director, "other-pilot", "pilot", navigation=4)
    other_lead = create_account(director, "other-lead", "mission_lead")
    mission = backend.create_mission(lead.token, _mission_positions())
    seat = _seat(mission, "pilot")
    first = backend.send_assignment(lead.token, mission.id, seat, profile.id)
    with pytest.raises(backend.ConflictError, match="too many pending"):
        backend.send_assignment(lead.token, mission.id, seat, other_profile.id)
    with pytest.raises(backend.NotFoundError):
        backend.withdraw_assignment(other_lead.token, mission.id, first.id)

    if close_by == "withdrawal":
        assert backend.withdraw_assignment(lead.token, mission.id, first.id).state == "cancelled"
        assert backend.withdraw_assignment(lead.token, mission.id, first.id).state == "cancelled"
    else:
        with db.transaction(write=True) as tx:
            tx.connection.execute("UPDATE assignments SET expires_at = 0 WHERE id = ?", (first.id,))

    assert _statuses(backend.list_assignments(crew.token, state="cancelled")) == {first.id: "cancelled"}
    assert profile.id in {
        candidate.profile.id for candidate in backend.list_eligible_crew(lead.token, mission.id, seat)
    }
    replacement = backend.send_assignment(lead.token, mission.id, seat, profile.id)
    assert replacement.id != first.id
    with pytest.raises(backend.ConflictError):
        backend.accept_assignment(crew.token, first.id)
    assert backend.accept_assignment(crew.token, replacement.id).state == "accepted"
    with pytest.raises(backend.ConflictError):
        backend.withdraw_assignment(lead.token, mission.id, replacement.id)


def test_director_cannot_list_or_use_foreign_data_by_id(director, lead, create_foreign_assignment):
    foreign_director, foreign_crew, foreign_mission, invitation = create_foreign_assignment()
    backend.accept_assignment(foreign_crew.token, invitation.id)
    own_mission = backend.create_mission(lead.token, _mission_positions())

    assert [mission.id for mission in backend.list_organization_missions(director)] == [
        own_mission.id
    ]
    assert backend.list_organization_missions(director, state="pending_approval") == []
    for operation in (
        backend.get_organization_mission,
        backend.list_organization_mission_assignments,
    ):
        with pytest.raises(backend.NotFoundError):
            operation(director, foreign_mission.id)
    with pytest.raises(backend.NotFoundError):
        backend.approve_mission(director, foreign_mission.id, 0)
    with pytest.raises(backend.NotFoundError):
        backend.reject_mission(director, foreign_mission.id, 0)

    persisted = backend.get_organization_mission(foreign_director, foreign_mission.id)
    assignments = backend.list_organization_mission_assignments(
        foreign_director, foreign_mission.id
    )
    assert persisted.state == "pending_approval"
    assert _statuses(assignments) == {invitation.id: "accepted"}


def test_mission_lead_cannot_use_foreign_mission_position_or_profile_ids(
    lead, create_foreign_assignment
):
    _, _, foreign_mission, invitation = create_foreign_assignment()
    own_mission = backend.create_mission(lead.token, _mission_positions())
    own_seat = _seat(own_mission, "pilot")

    assert {mission.id for mission in backend.list_missions(lead.token)} == {own_mission.id}
    for operation in (
        backend.get_mission,
        backend.list_mission_assignments,
        backend.recommend_crew,
    ):
        with pytest.raises(backend.NotFoundError):
            operation(lead.token, foreign_mission.id)
    with pytest.raises(backend.NotFoundError):
        backend.list_eligible_crew(lead.token, foreign_mission.id, invitation.position_id)
    with pytest.raises(backend.NotFoundError):
        backend.list_eligible_crew(lead.token, own_mission.id, invitation.position_id)
    assert backend.list_eligible_crew(lead.token, own_mission.id, own_seat) == []
    with pytest.raises(backend.NotFoundError):
        backend.send_assignment(
            lead.token,
            foreign_mission.id,
            invitation.position_id,
            invitation.crew_member_profile_id,
        )
    with pytest.raises(backend.NotFoundError):
        backend.send_assignment(
            lead.token, own_mission.id, own_seat, invitation.crew_member_profile_id
        )
    assert backend.list_mission_assignments(lead.token, own_mission.id) == []


def test_mission_lead_can_only_access_their_own_missions(
    director, lead, create_account, register_crew
):
    colleague = create_account(director, "another-lead", "mission_lead")
    _, profile = register_crew(director, "pilot", "pilot", navigation=3)
    own_mission = backend.create_mission(lead.token, _mission_positions())
    colleague_mission = backend.create_mission(colleague.token, _mission_positions())
    colleague_seat = _seat(colleague_mission, "pilot")

    assert [mission.id for mission in backend.list_missions(lead.token, state="created")] == [
        own_mission.id
    ]
    for operation, arguments in (
        (backend.get_mission, (colleague_mission.id,)),
        (backend.list_mission_assignments, (colleague_mission.id,)),
        (backend.recommend_crew, (colleague_mission.id,)),
        (backend.list_eligible_crew, (colleague_mission.id, colleague_seat)),
        (backend.send_assignment, (colleague_mission.id, colleague_seat, profile.id)),
    ):
        with pytest.raises(backend.NotFoundError):
            operation(lead.token, *arguments)

    assert backend.list_mission_assignments(colleague.token, colleague_mission.id) == []
    created = backend.list_organization_missions(director, state="created")
    assert {mission.id for mission in created} == {own_mission.id, colleague_mission.id}


def test_crew_member_cannot_read_or_respond_to_a_foreign_assignment(
    director, lead, register_crew, create_foreign_assignment
):
    _, foreign_crew, foreign_mission, foreign_invite = create_foreign_assignment()
    crew, profile = register_crew(director, "pilot", "pilot", navigation=3)
    own_mission = backend.create_mission(lead.token, _mission_positions())
    own_invite = backend.send_assignment(
        lead.token, own_mission.id, _seat(own_mission, "pilot"), profile.id
    )

    assert _statuses(backend.list_assignments(crew.token)) == {own_invite.id: "created"}
    for operation in (
        backend.get_assigned_mission,
        backend.accept_assignment,
        backend.reject_assignment,
    ):
        with pytest.raises(backend.NotFoundError):
            operation(crew.token, foreign_invite.id)

    assigned_mission = backend.get_assigned_mission(foreign_crew.token, foreign_invite.id)
    assert assigned_mission.id == foreign_mission.id
    assert _statuses(backend.list_assignments(foreign_crew.token)) == {foreign_invite.id: "created"}


def test_unavailable_crew_cannot_accept_an_existing_invitation(director, lead, register_crew):
    pilot, profile = register_crew(director, "pilot", "pilot", navigation=3)
    _, medic = register_crew(director, "medic", "medic", radio=2)
    mission = backend.create_mission(lead.token, _mission_positions())
    invitation = backend.send_assignment(lead.token, mission.id, _seat(mission, "pilot"), profile.id)
    medic_invitation = backend.send_assignment(
        lead.token, mission.id, _seat(mission, "medic"), medic.id
    )
    backend.set_availability(pilot.token, False)

    with pytest.raises(backend.ConflictError):
        backend.accept_assignment(pilot.token, invitation.id)

    assert backend.get_mission(lead.token, mission.id).state == "pending_assignments"
    assert _statuses(backend.list_mission_assignments(lead.token, mission.id)) == {
        invitation.id: "created",
        medic_invitation.id: "created",
    }
    assert backend.get_crew_profile(pilot.token).available is False


def test_crew_member_cannot_receive_invitations_for_two_positions_on_one_mission(
    director, lead, register_crew
):
    _, profile = register_crew(director, "pilot", "pilot")
    mission = backend.create_mission(lead.token, (_position("pilot"), _position("pilot")))
    first, second = mission.positions
    invitation = backend.send_assignment(lead.token, mission.id, first.id, profile.id)

    with pytest.raises(backend.ConflictError):
        backend.send_assignment(lead.token, mission.id, second.id, profile.id)

    assert _statuses(backend.list_mission_assignments(lead.token, mission.id)) == {
        invitation.id: "created"
    }
    assert backend.get_mission(lead.token, mission.id).state == "created"


@pytest.mark.parametrize("same_position", [True, False], ids=["one-position", "one-crew-member"])
def test_competing_acceptances_cannot_create_duplicate_commitments(
    create_organization, create_account, register_crew, same_position
):
    director = create_organization("director", crew_size=1).access_token
    lead = create_account(director, "lead", "mission_lead")
    first_crew, first_profile = register_crew(director, "first-pilot", "pilot")
    first_mission = backend.create_mission(lead.token, (_position("pilot"),))
    if same_position:
        second_crew, second_profile = register_crew(director, "second-pilot", "pilot")
        second_mission = first_mission
    else:
        second_crew, second_profile = first_crew, first_profile
        second_mission = backend.create_mission(lead.token, (_position("pilot"),))

    first = backend.send_assignment(
        lead.token, first_mission.id, _seat(first_mission, "pilot"), first_profile.id
    )
    second = backend.send_assignment(
        lead.token, second_mission.id, _seat(second_mission, "pilot"), second_profile.id
    )
    start = Barrier(2, timeout=10)

    def accept(token, assignment_id):
        start.wait()
        try:
            return backend.accept_assignment(token, assignment_id)
        except backend.ConflictError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = (
            pool.submit(accept, first_crew.token, first.id),
            pool.submit(accept, second_crew.token, second.id),
        )
        outcomes = [attempt.result(timeout=15) for attempt in attempts]

    winner, = (assignment for assignment in outcomes if assignment is not None)
    assert winner.id in (first.id, second.id)
    for mission_id in {first_mission.id, second_mission.id}:
        assignments = [item for item in (first, second) if item.mission_id == mission_id]
        losing_state = "cancelled" if same_position else "created"
        assert _statuses(backend.list_mission_assignments(lead.token, mission_id)) == {
            item.id: "accepted" if item.id == winner.id else losing_state for item in assignments
        }
        expected_state = (
            "pending_approval" if mission_id == winner.mission_id else "pending_assignments"
        )
        assert backend.get_mission(lead.token, mission_id).state == expected_state


def test_crew_member_cannot_read_or_respond_to_a_teammates_assignment(
    director, lead, register_crew
):
    pilot, profile = register_crew(director, "pilot", "pilot", navigation=3)
    other, _ = register_crew(director, "other-pilot", "pilot", navigation=3)
    mission = backend.create_mission(lead.token, _mission_positions())
    invitation = backend.send_assignment(lead.token, mission.id, _seat(mission, "pilot"), profile.id)

    assert backend.list_assignments(other.token) == []
    for operation in (
        backend.get_assigned_mission,
        backend.accept_assignment,
        backend.reject_assignment,
    ):
        with pytest.raises(backend.NotFoundError):
            operation(other.token, invitation.id)

    assert backend.get_assigned_mission(pilot.token, invitation.id).id == mission.id
    assert _statuses(backend.list_assignments(pilot.token)) == {invitation.id: "created"}
    assert backend.get_mission(lead.token, mission.id).state == "created"


def test_write_operations_reject_other_account_roles(
    create_organization, create_account, register_crew
):
    director = create_organization("director", crew_size=1).access_token
    lead = create_account(director, "lead", "mission_lead")
    committed, committed_profile = register_crew(director, "committed", "pilot")
    invited, invited_profile = register_crew(director, "invited", "pilot")
    positions = (_position("pilot"),)
    reviewing = backend.create_mission(lead.token, positions)
    staffing = backend.create_mission(lead.token, positions)
    open_mission = backend.create_mission(lead.token, positions)
    accepted = backend.send_assignment(
        lead.token, reviewing.id, _seat(reviewing, "pilot"), committed_profile.id
    )
    backend.accept_assignment(committed.token, accepted.id)
    pending = backend.send_assignment(
        lead.token, staffing.id, _seat(staffing, "pilot"), invited_profile.id
    )

    operations_by_role = {
        "director": (
            (backend.create_mission_lead, ("unauthorized-lead", "test password")),
            (backend.create_crew_member, ("unauthorized-crew", "test password")),
            (backend.approve_mission, (reviewing.id, 0)),
            (backend.reject_mission, (reviewing.id, 0)),
        ),
        "mission_lead": (
            (backend.create_mission, (positions,)),
            (
                backend.send_assignment,
                (open_mission.id, _seat(open_mission, "pilot"), invited_profile.id),
            ),
        ),
        "crew_member": (
            (partial(backend.create_crew_profile, available=True), ("pilot", ())),
            (backend.set_availability, (False,)),
            (backend.accept_assignment, (pending.id,)),
            (backend.reject_assignment, (pending.id,)),
        ),
    }
    tokens_by_role = {
        "director": director,
        "mission_lead": lead.token,
        "crew_member": invited.token,
    }
    for allowed_role, operations in operations_by_role.items():
        for role, token in tokens_by_role.items():
            if role != allowed_role:
                for operation, arguments in operations:
                    with pytest.raises(backend.AuthorizationError):
                        operation(token, *arguments)

    assert {user.username for user in backend.list_users(director)} == {
        "director", "lead", "committed", "invited"
    }
    missions = backend.list_organization_missions(director)
    assert {mission.id: mission.state for mission in missions} == {
        reviewing.id: "pending_approval",
        staffing.id: "pending_assignments",
        open_mission.id: "created",
    }
    assert _statuses(backend.list_mission_assignments(lead.token, reviewing.id)) == {
        accepted.id: "accepted"
    }
    assert _statuses(backend.list_mission_assignments(lead.token, staffing.id)) == {
        pending.id: "created"
    }
    assert backend.list_mission_assignments(lead.token, open_mission.id) == []
    assert backend.get_crew_profile(invited.token).available is True


def test_real_matcher_locks_crew_only_while_they_have_an_accepted_assignment(
    director, lead, create_account, register_crew
):
    other_lead = create_account(director, "other-lead", "mission_lead")
    withdrawn, withdrawn_profile = register_crew(director, "specialist-pilot", "pilot", navigation=5)
    _, free_medic = register_crew(director, "free-medic", "medic", radio=2)
    first = backend.create_mission(
        lead.token, (_position("pilot", navigation=3), _position("medic", radio=4))
    )
    second = backend.create_mission(
        other_lead.token, (_position("pilot", navigation=5), _position("medic", radio=2))
    )
    competing = backend.create_mission(
        other_lead.token, (_position("pilot", navigation=3), _position("pilot", navigation=3))
    )
    pilot_invitation = backend.send_assignment(
        lead.token, first.id, _seat(first, "pilot"), withdrawn_profile.id
    )
    assert backend.recommend_crew(other_lead.token, second.id) is not None

    backup_invitation = backend.send_assignment(
        other_lead.token, competing.id, _seat(competing, "pilot"), withdrawn_profile.id
    )
    committed, committed_profile = register_crew(director, "committed-medic", "medic", radio=4)
    medic_invitation = backend.send_assignment(
        lead.token, first.id, _seat(first, "medic"), committed_profile.id
    )
    backend.accept_assignment(withdrawn.token, pilot_invitation.id)
    assert backend.recommend_crew(other_lead.token, second.id) is None

    backend.reject_assignment(withdrawn.token, pilot_invitation.id)
    backend.accept_assignment(committed.token, medic_invitation.id)

    assert _statuses(backend.list_assignments(withdrawn.token)) == {
        pilot_invitation.id: "rejected",
        backup_invitation.id: "created",
    }
    assert backend.recommend_crew(lead.token, first.id) is None
    assert backend.recommend_crew(other_lead.token, second.id) is not None

    _, replacement = register_crew(director, "replacement-pilot", "pilot", navigation=3)

    first_plan = backend.recommend_crew(lead.token, first.id)
    assert first_plan is not None and first_plan.mission_id == first.id
    assert {
        item.position_id: item.crew_member_profile_id for item in first_plan.positions
    } == {_seat(first, "pilot"): replacement.id}
    second_plan = backend.recommend_crew(other_lead.token, second.id)
    assert second_plan is not None and second_plan.mission_id == second.id
    assert {
        item.position_id: item.crew_member_profile_id for item in second_plan.positions
    } == {
        _seat(second, "pilot"): withdrawn_profile.id,
        _seat(second, "medic"): free_medic.id,
    }

    # Both eligible pilots are needed to staff the two missions in the plan.
    assert backend.recommend_crew(other_lead.token, competing.id) is None
