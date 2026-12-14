"""Capture the public backend's matcher inputs using records in real SQLite."""

import json
from dataclasses import dataclass
from inspect import signature
from unittest.mock import patch
from uuid import uuid4

import pytest

from mission_control import auto_matcher, backend, db
from mission_control.models import MissionRecommendation, PositionRecommendation


@dataclass(frozen=True)
class SeededMission:
    id: str
    positions: dict[str, str]


@dataclass(frozen=True)
class MatcherScenario:
    token: backend.AccessToken
    requested: SeededMission
    other_lead_mission: SeededMission
    new_mission: SeededMission
    foreign_mission: SeededMission
    foreign_profile_id: str
    profiles: dict[str, str]


@pytest.fixture
def scenario(create_organization, create_account):
    director = create_organization("director").access_token
    lead = create_account(director, "lead", "mission_lead")
    other_lead = create_account(director, "other-lead", "mission_lead")
    foreign_director = create_organization("foreign-director").access_token
    foreign_lead = create_account(foreign_director, "foreign-lead", "mission_lead")

    # Seed valid persisted records so these tests reach recommend_crew while the
    # mission, assignment, and profile write endpoints are still under development.
    with db.transaction(write=True) as tx:
        requested = _seed_mission(tx, lead.user, "pending_assignments")
        other = _seed_mission(tx, other_lead.user, "pending_assignments")
        new = _seed_mission(tx, lead.user, "created")
        closed = _seed_mission(tx, lead.user, "rejected")
        foreign = _seed_mission(tx, foreign_lead.user, "created")
        organization = lead.user.organization_id
        profiles = {
            "busy": _seed_profile(tx, organization, "busy", "pilot", navigation=5),
            "invited": _seed_profile(tx, organization, "invited", "medic", radio=3),
            "declined": _seed_profile(
                tx, organization, "declined", "medic", available=False, navigation=0, radio=4
            ),
            "free_pilot": _seed_profile(tx, organization, "free-pilot", "pilot", navigation=3),
            "free_medic": _seed_profile(tx, organization, "free-medic", "medic", radio=4),
        }
        foreign_profile = _seed_profile(
            tx, foreign_lead.user.organization_id, "foreign-medic", "medic", radio=4
        )
        invitations = (
            (requested, "pilot", "busy", "accepted"),
            (requested, "medic", "invited", "created"),
            (requested, "medic", "declined", "rejected"),
            (other, "pilot", "busy", "created"),
            (other, "medic", "declined", "rejected"),
            (closed, "pilot", "free_pilot", "cancelled"),
            (closed, "medic", "declined", "cancelled"),
        )
        tx.connection.executemany(
            """INSERT INTO assignments (id, mission_id, position_id, crew_member_profile_id, state)
               VALUES (?, ?, ?, ?, ?)""",
            [
                (str(uuid4()), mission.id, mission.positions[role], profiles[name], state)
                for mission, role, name, state in invitations
            ],
        )

    return MatcherScenario(
        lead.token, requested, other, new, foreign, foreign_profile, profiles
    )


def _seed_mission(tx, lead, state):
    position_ids = {"pilot": str(uuid4()), "medic": str(uuid4())}
    positions = [
        {
            "id": position_ids["pilot"],
            "role": "pilot",
            "min_skills": [{"skill_name": "navigation", "min_value": 3}],
        },
        {
            "id": position_ids["medic"],
            "role": "medic",
            "min_skills": [{"skill_name": "radio", "min_value": 2}],
        },
    ]
    mission_id = str(uuid4())
    tx.connection.execute(
        """INSERT INTO missions (id, organization_id, mission_lead_id, state, positions)
           VALUES (?, ?, ?, ?, ?)""",
        (mission_id, lead.organization_id, lead.id, state, json.dumps(positions)),
    )
    return SeededMission(mission_id, position_ids)


def _seed_profile(tx, organization_id, username, role, *, available=True, **skills):
    user = db.create_user(tx, organization_id, "crew_member", username, db.PasswordHash("unused"))
    profile_id = str(uuid4())
    tx.connection.execute(
        """INSERT INTO crew_member_profiles (id, user_id, role, available, skills)
           VALUES (?, ?, ?, ?, ?)""",
        (
            profile_id,
            user.id,
            role,
            available,
            json.dumps([{"skill_name": name, "value": value} for name, value in skills.items()]),
        ),
    )
    return profile_id


@pytest.fixture
def matcher():
    with patch.object(auto_matcher, "match", autospec=True, return_value=[]) as match:
        yield match


_MATCH_SIGNATURE = signature(auto_matcher.match)


def _matcher_inputs(matcher):
    matcher.assert_called_once()
    call = _MATCH_SIGNATURE.bind(*matcher.call_args.args, **matcher.call_args.kwargs)
    return call.arguments["missions"], call.arguments["crew_members"]


def _recommendation(mission, **crew_by_role):
    positions = []
    for role, profile_id in crew_by_role.items():
        position = PositionRecommendation()
        position.position_id = mission.positions[role]
        position.crew_member_profile_id = profile_id
        positions.append(position)
    recommendation = MissionRecommendation()
    recommendation.mission_id = mission.id
    recommendation.positions = tuple(positions)
    return recommendation


def test_matcher_receives_all_and_only_the_current_organizations_crew(scenario, matcher):
    assert backend.recommend_crew(scenario.token, scenario.requested.id) is None

    _, crew = _matcher_inputs(matcher)
    profile_ids = [member.profile.id for member in crew]
    assert scenario.foreign_profile_id not in profile_ids
    assert sorted(profile_ids) == sorted(scenario.profiles.values())


def test_matcher_receives_full_profiles_availability_commitments_and_prior_declines(
    scenario, matcher
):
    backend.recommend_crew(scenario.token, scenario.requested.id)

    _, crew = _matcher_inputs(matcher)
    by_id = {member.profile.id: member for member in crew}
    declined = by_id[scenario.profiles["declined"]]
    assert declined.profile.role == "medic"
    assert {(skill.skill_name, skill.value) for skill in declined.profile.skills} == {
        ("navigation", 0), ("radio", 4)
    }
    assert declined.profile.available is False
    assert declined.declined_mission_ids == {scenario.requested.id, scenario.other_lead_mission.id}

    pending_positions = {
        "busy": {scenario.other_lead_mission.id: scenario.other_lead_mission.positions["pilot"]},
        "invited": {scenario.requested.id: scenario.requested.positions["medic"]},
    }
    for name in scenario.profiles:
        member = by_id[scenario.profiles[name]]
        assert member.pending_positions == pending_positions.get(name, {}), name
        assert member.has_accepted_assignment is (name == "busy"), name
        if name != "declined":
            assert member.profile.available is True, name
            assert member.declined_mission_ids == frozenset(), name


def test_matcher_receives_only_open_positions_across_the_organizations_staffable_missions(
    scenario, matcher
):
    backend.recommend_crew(scenario.token, scenario.requested.id)

    missions, _ = _matcher_inputs(matcher)
    mission_ids = [mission.mission_id for mission in missions]
    assert scenario.foreign_mission.id not in mission_ids
    assert sorted(mission_ids) == sorted(
        (scenario.requested.id, scenario.other_lead_mission.id, scenario.new_mission.id)
    )
    positions = {
        mission.mission_id: {
            (
                position.id,
                position.role,
                tuple((skill.skill_name, skill.min_value) for skill in position.min_skills),
            )
            for position in mission.open_positions
        }
        for mission in missions
    }
    assert positions == {
        scenario.requested.id: {(scenario.requested.positions["medic"], "medic", (("radio", 2),))},
        scenario.other_lead_mission.id: {
            (scenario.other_lead_mission.positions["pilot"], "pilot", (("navigation", 3),)),
            (scenario.other_lead_mission.positions["medic"], "medic", (("radio", 2),)),
        },
        scenario.new_mission.id: {
            (scenario.new_mission.positions["pilot"], "pilot", (("navigation", 3),)),
            (scenario.new_mission.positions["medic"], "medic", (("radio", 2),)),
        },
    }


def test_recommend_crew_returns_the_plan_for_the_requested_mission(scenario, matcher):
    matcher.return_value = [
        _recommendation(scenario.requested, medic=scenario.profiles["free_medic"])
    ]

    plan = backend.recommend_crew(scenario.token, scenario.requested.id)

    _matcher_inputs(matcher)
    assert plan.mission_id == scenario.requested.id
    position, = plan.positions
    assert (position.position_id, position.crew_member_profile_id) == (
        scenario.requested.positions["medic"], scenario.profiles["free_medic"]
    )


def test_recommend_crew_returns_none_when_only_another_mission_was_matched(scenario, matcher):
    matcher.return_value = [
        _recommendation(
            scenario.other_lead_mission,
            pilot=scenario.profiles["free_pilot"],
            medic=scenario.profiles["free_medic"],
        )
    ]

    assert backend.recommend_crew(scenario.token, scenario.requested.id) is None
    _matcher_inputs(matcher)
