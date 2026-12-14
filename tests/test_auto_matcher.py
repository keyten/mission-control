"""Specify the matcher with in-memory missions and crew."""

from inspect import signature
from unittest.mock import patch

import pytest
from ortools.sat.python import cp_model

from mission_control import auto_matcher
from mission_control.auto_matcher import MatchCrewMember, MatchMission
from mission_control.models import (
    CrewMemberProfile,
    CrewMemberProfileId,
    CrewRole,
    CrewSkill,
    MinimumSkill,
    MissionId,
    MissionPosition,
    MissionRecommendation,
    PositionId,
    SkillName,
    UserId,
)


def _position(
    name: str, *, role: str = "pilot", **minimum_skills: int
) -> MissionPosition:
    requirements = []
    for skill_name, minimum in minimum_skills.items():
        requirement = MinimumSkill()
        requirement.skill_name = SkillName(skill_name)
        requirement.min_value = minimum
        requirements.append(requirement)

    position = MissionPosition()
    position.id = PositionId(name)
    position.role = CrewRole(role)
    position.min_skills = tuple(requirements)
    return position


def _mission(name: str, *positions: MissionPosition) -> MatchMission:
    mission = MatchMission()
    mission.mission_id = MissionId(name)
    mission.open_positions = positions
    return mission


def _crew_member(
    name: str,
    *,
    role: str = "pilot",
    available: bool = True,
    skills: dict[str, int] | None = None,
    has_accepted_assignment: bool = False,
    pending_positions: dict[MissionId, PositionId] | None = None,
    declined_mission_ids: frozenset[MissionId] = frozenset(),
) -> MatchCrewMember:
    crew_skills = []
    for skill_name, value in (skills or {}).items():
        skill = CrewSkill()
        skill.skill_name = SkillName(skill_name)
        skill.value = value
        crew_skills.append(skill)

    profile = CrewMemberProfile()
    profile.id = CrewMemberProfileId(name)
    profile.user_id = UserId(f"user-{name}")
    profile.role = CrewRole(role)
    profile.available = available
    profile.skills = tuple(crew_skills)

    member = MatchCrewMember()
    member.profile = profile
    member.has_accepted_assignment = has_accepted_assignment
    if pending_positions is not None:
        member.pending_positions = pending_positions
    member.declined_mission_ids = declined_mission_ids
    return member


def _assignments(
    plan: list[MissionRecommendation],
) -> dict[MissionId, dict[PositionId, CrewMemberProfileId]]:
    assert isinstance(plan, list)
    assignments = {}
    assigned_crew = set()
    for mission in plan:
        assert mission.mission_id not in assignments
        positions = {}
        for position in mission.positions:
            assert position.position_id not in positions
            assert position.crew_member_profile_id not in assigned_crew
            positions[position.position_id] = position.crew_member_profile_id
            assigned_crew.add(position.crew_member_profile_id)
        assignments[mission.mission_id] = positions
    return assignments


@pytest.mark.parametrize("crew_count", [0, 1])
def test_no_missions_returns_an_empty_plan(crew_count: int) -> None:
    crew = (_crew_member("pilot"),)[:crew_count]

    assert auto_matcher.match((), crew) == []


def test_no_crew_returns_an_empty_plan() -> None:
    mission = _mission("flight", _position("pilot-seat"))

    assert auto_matcher.match((mission,), ()) == []


def test_one_eligible_crew_member_staffs_one_mission() -> None:
    mission = _mission("flight", _position("pilot-seat", navigation=5))
    crew = (_crew_member("pilot", skills={"navigation": 5}),)

    assert _assignments(auto_matcher.match((mission,), crew)) == {
        "flight": {"pilot-seat": "pilot"},
    }


@pytest.mark.parametrize(
    "crew_options",
    [
        pytest.param({"available": False}, id="unavailable"),
        pytest.param({"role": "medic"}, id="wrong-role"),
        pytest.param({"skills": {"navigation": 4, "radio": 3}}, id="below-minimum"),
        pytest.param({"skills": {"navigation": 5}}, id="missing-required-skill"),
        pytest.param({"has_accepted_assignment": True}, id="accepted-assignment"),
    ],
)
def test_ineligible_crew_member_is_excluded(crew_options: dict) -> None:
    mission = _mission("flight", _position("pilot-seat", navigation=5, radio=3))
    options = {"skills": {"navigation": 5, "radio": 3}} | crew_options
    crew = (_crew_member("candidate", **options),)

    assert auto_matcher.match((mission,), crew) == []


def test_pending_invitation_allows_the_invited_position_and_other_missions() -> None:
    invited = _position("invited-seat")
    uninvited = _position("uninvited-seat", navigation=5)
    mission = _mission("first", invited, uninvited)
    other = _mission("other", _position("other-seat", navigation=5))
    crew = (
        _crew_member(
            "invited-pilot", skills={"navigation": 5},
            pending_positions={mission.mission_id: invited.id},
        ),
        _crew_member("other-pilot"),
    )

    assert _assignments(auto_matcher.match((_mission("first", invited),), crew[:1])) == {
        "first": {"invited-seat": "invited-pilot"},
    }
    assert _assignments(auto_matcher.match((mission, other), crew)) == {
        "other": {"other-seat": "invited-pilot"},
    }


def test_decline_excludes_the_crew_member_from_that_mission_only() -> None:
    declined = _mission("declined", _position("declined-seat"))
    other = _mission("other", _position("other-seat"))
    crew = (
        _crew_member("pilot", declined_mission_ids=frozenset({declined.mission_id})),
        _crew_member("second-pilot"),
    )

    assert _assignments(auto_matcher.match((declined, other), crew)) == {
        "declined": {"declined-seat": "second-pilot"},
        "other": {"other-seat": "pilot"},
    }


def test_one_crew_member_cannot_staff_two_simultaneous_missions() -> None:
    missions = (
        _mission("first", _position("first-seat")),
        _mission("second", _position("second-seat")),
    )
    crew = (_crew_member("pilot"),)

    assert _assignments(auto_matcher.match(missions, crew)) in (
        {"first": {"first-seat": "pilot"}},
        {"second": {"second-seat": "pilot"}},
    )


def test_mission_is_omitted_when_only_some_positions_can_be_filled() -> None:
    mission = _mission("flight", _position("lead-pilot"), _position("second-pilot"))
    crew = (_crew_member("pilot"), _crew_member("medic", role="medic"))

    assert auto_matcher.match((mission,), crew) == []


def test_greedy_optimum_skips_cp_sat() -> None:
    missions = (
        _mission("routine", _position("routine-seat", navigation=3)),
        _mission("advanced", _position("advanced-seat", navigation=5)),
    )
    crew = (
        _crew_member("specialist", skills={"navigation": 5}),
        _crew_member("junior", skills={"navigation": 3}),
    )

    with patch.object(auto_matcher, "_solve_with_cp_sat", autospec=True) as solve:
        plan = auto_matcher.match(missions, crew)

    solve.assert_not_called()
    assert _assignments(plan) == {
        "routine": {"routine-seat": "junior"},
        "advanced": {"advanced-seat": "specialist"},
    }


@pytest.fixture
def scarce_crew() -> tuple[tuple[MatchMission, ...], tuple[MatchCrewMember, ...]]:
    # The mixed mission has one candidate per seat. Each specialist is also
    # required to staff their own two-person team, so filling mixed first
    # leaves both other missions short. The two single-role teams can coexist.
    missions = (
        _mission(
            "mixed",
            _position("mixed-pilot", navigation=5),
            _position("mixed-medic", role="medic", medicine=5),
        ),
        _mission("pilots", _position("pilot-1"), _position("pilot-2")),
        _mission(
            "medics",
            _position("medic-1", role="medic"),
            _position("medic-2", role="medic"),
        ),
    )
    crew = (
        _crew_member("specialist-pilot", skills={"navigation": 5}),
        _crew_member("junior-pilot"),
        _crew_member("specialist-medic", role="medic", skills={"medicine": 5}),
        _crew_member("junior-medic", role="medic"),
    )
    return missions, crew


MIXED_MISSION_PLAN = {
    "mixed": {"mixed-pilot": "specialist-pilot", "mixed-medic": "specialist-medic"},
}


def test_cp_sat_improves_a_suboptimal_greedy_plan(scarce_crew) -> None:
    missions, crew = scarce_crew
    assert auto_matcher._staffing_upper_bound(missions, crew) == 2
    assert _assignments(auto_matcher._greedy_match(missions, crew)) == MIXED_MISSION_PLAN

    with patch.object(
        auto_matcher, "_solve_with_cp_sat", wraps=auto_matcher._solve_with_cp_sat
    ) as solve:
        plan = auto_matcher.match(missions, crew)

    solve.assert_called_once()
    staffed = _assignments(plan)
    assert set(staffed) == {"pilots", "medics"}
    assert set(staffed["pilots"]) == {"pilot-1", "pilot-2"}
    assert set(staffed["pilots"].values()) == {"specialist-pilot", "junior-pilot"}
    assert set(staffed["medics"]) == {"medic-1", "medic-2"}
    assert set(staffed["medics"].values()) == {"specialist-medic", "junior-medic"}


def test_greedy_at_the_configured_optimality_target_skips_cp_sat(scarce_crew) -> None:
    missions, crew = scarce_crew

    with patch.object(auto_matcher, "_solve_with_cp_sat", autospec=True) as solve:
        plan = auto_matcher.match(missions, crew, target_optimality=0.5)

    solve.assert_not_called()
    assert _assignments(plan) == MIXED_MISSION_PLAN


def test_solver_timeout_without_a_solution_returns_the_greedy_plan(scarce_crew) -> None:
    missions, crew = scarce_crew
    budget = 0.01
    solver_signature = signature(auto_matcher._solve_with_cp_sat)

    # Simulate budget expiry before a feasible solution is found.
    with patch.object(
        auto_matcher, "_solve_with_cp_sat", autospec=True, return_value=None
    ) as solve:
        plan = auto_matcher.match(missions, crew, time_limit_seconds=budget)

    solve.assert_called_once()
    call = solver_signature.bind(*solve.call_args.args, **solve.call_args.kwargs)
    assert call.arguments["missions"] == missions
    assert call.arguments["crew_members"] == crew
    assert _assignments(call.arguments["initial_plan"]) == MIXED_MISSION_PLAN
    assert call.arguments["staffing_upper_bound"] == 2
    assert call.arguments["time_limit_seconds"] == budget
    assert call.arguments["target_optimality"] == 0.95
    assert _assignments(plan) == MIXED_MISSION_PLAN


def test_cp_sat_unknown_status_returns_the_greedy_plan(scarce_crew) -> None:
    missions, crew = scarce_crew
    budget = 0.01

    with patch.object(
        cp_model.CpSolver, "solve", autospec=True, return_value=cp_model.UNKNOWN
    ) as solve:
        plan = auto_matcher.match(missions, crew, time_limit_seconds=budget)

    solve.assert_called_once()
    solver = solve.call_args.args[0]
    assert solver.parameters.max_time_in_seconds == budget
    assert _assignments(plan) == MIXED_MISSION_PLAN
