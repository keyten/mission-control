"""Staff as many simultaneous missions as possible from an in-memory batch."""

from collections import Counter, defaultdict, deque
from collections.abc import Iterable
from dataclasses import dataclass
from math import isfinite
from sys import float_info

from .models import (
    CrewMemberProfile,
    CrewMemberProfileId,
    CrewRole,
    MissionId,
    MissionPosition,
    MissionRecommendation,
    PositionId,
    PositionRecommendation,
    SkillName,
)


class MatchMission:
    mission_id: MissionId
    open_positions: tuple[MissionPosition, ...]


class MatchCrewMember:
    profile: CrewMemberProfile
    has_accepted_assignment: bool
    declined_mission_ids: frozenset[MissionId]
    pending_positions: dict[MissionId, PositionId] | None = None


type _Skills = dict[SkillName, int | float]
type _Candidates = dict[PositionId, tuple[CrewMemberProfileId, ...]]
type _Team = dict[PositionId, CrewMemberProfileId]
type _Schedule = dict[MissionId, _Team]


@dataclass(frozen=True, slots=True)
class _Slot:
    role: CrewRole
    minimums: _Skills


@dataclass(frozen=True, slots=True)
class _Person:
    role: CrewRole
    skills: _Skills
    declined: frozenset[MissionId]
    pending_positions: dict[MissionId, PositionId]


@dataclass(frozen=True, slots=True)
class _Problem:
    slots: dict[MissionId, dict[PositionId, _Slot]]
    people: dict[CrewMemberProfileId, _Person]
    active: dict[MissionId, _Candidates]


def match(
    missions: tuple[MatchMission, ...],
    crew_members: tuple[MatchCrewMember, ...],
    *,
    time_limit_seconds: float | None = 5.0,
    target_optimality: float = 0.95,
) -> list[MissionRecommendation]:
    """Return complete recommendations in mission ID and position ID order.

    A zero budget uses greedy only. None allows CP-SAT to run without a time
    limit if the greedy count falls short of the target fraction of the bound.
    The budget applies to the solver after preprocessing and model construction.
    Configured role and skill names are compared as stored.
    """
    if time_limit_seconds is not None:
        _validate_number(time_limit_seconds, "Time limit")
        if not 0 <= time_limit_seconds <= float_info.max:
            raise ValueError("Time limit must be a finite nonnegative duration")
    _validate_number(target_optimality, "Target optimality")
    if not 0 <= target_optimality <= 1:
        raise ValueError("Target optimality must be between 0 and 1")

    problem = _prepare(missions, crew_members)
    upper = _upper_bound(problem)
    greedy = _recommendations(_greedy_schedule(problem))
    if not _should_solve(len(greedy), upper, time_limit_seconds, target_optimality):
        return greedy

    improved = _solve_with_cp_sat(
        missions,
        crew_members,
        greedy,
        staffing_upper_bound=upper,
        time_limit_seconds=time_limit_seconds,
        target_optimality=target_optimality,
        _problem=problem,
    )
    if improved is not None and len(improved) > len(greedy):
        return improved
    return greedy


def _should_solve(
    lower: int, upper: int, time_limit_seconds: float | None, target_optimality: float
) -> bool:
    if lower > upper:
        raise RuntimeError("The greedy schedule exceeds the analytical upper bound")
    return upper > lower and time_limit_seconds != 0 and lower / upper < target_optimality


def _validate_name(value: str, label: str, *, allow_surrounding_whitespace: bool = False) -> None:
    if allow_surrounding_whitespace:
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{label} must be a nonblank string")
    elif not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{label} must be a nonempty string without surrounding whitespace")


def _validate_number(value: int | float, label: str) -> None:
    if type(value) is int or (type(value) is float and isfinite(value)):
        return
    raise ValueError(f"{label} must be a finite int or float")


def _skill_map(values: Iterable[tuple[SkillName, int | float]]) -> _Skills:
    skills: _Skills = {}
    for name, level in values:
        _validate_name(name, "Skill name", allow_surrounding_whitespace=True)
        _validate_number(level, "Skill level or minimum")
        if name in skills:
            raise ValueError(f"Duplicate skill: {name}")
        skills[name] = level
    return skills


def _snapshot_missions(
    missions: tuple[MatchMission, ...],
) -> dict[MissionId, dict[PositionId, _Slot]]:
    slots: dict[MissionId, dict[PositionId, _Slot]] = {}
    for mission in missions:
        _validate_name(mission.mission_id, "Mission ID")
        if mission.mission_id in slots:
            raise ValueError(f"Duplicate mission ID: {mission.mission_id}")

        positions: dict[PositionId, _Slot] = {}
        for position in mission.open_positions:
            _validate_name(position.id, "Position ID")
            _validate_name(position.role, "Position role", allow_surrounding_whitespace=True)
            if position.id in positions:
                raise ValueError(
                    f"Duplicate position ID in mission {mission.mission_id}: {position.id}"
                )
            minimums = _skill_map(
                (skill.skill_name, skill.min_value) for skill in position.min_skills
            )
            positions[position.id] = _Slot(position.role, minimums)
        if not positions:
            raise ValueError(f"Mission {mission.mission_id} has no open positions")
        slots[mission.mission_id] = positions
    return slots


def _snapshot_people(
    crew_members: tuple[MatchCrewMember, ...],
) -> dict[CrewMemberProfileId, _Person]:
    people: dict[CrewMemberProfileId, _Person] = {}
    seen: set[CrewMemberProfileId] = set()
    for member in crew_members:
        profile = member.profile
        _validate_name(profile.id, "Crew profile ID")
        _validate_name(profile.role, "Crew role", allow_surrounding_whitespace=True)
        if profile.id in seen:
            raise ValueError(f"Duplicate crew profile ID: {profile.id}")
        seen.add(profile.id)

        available = profile.available
        accepted = member.has_accepted_assignment
        if not isinstance(available, bool) or not isinstance(accepted, bool):
            raise ValueError("Crew availability and accepted assignment flag must be booleans")
        if isinstance(member.declined_mission_ids, (str, bytes)):
            raise ValueError("Declined mission IDs must be a collection of IDs")
        declined = frozenset(member.declined_mission_ids)
        for mission_id in declined:
            _validate_name(mission_id, "Declined mission ID")
        pending_positions = dict(member.pending_positions or {})
        for mission_id, position_id in pending_positions.items():
            _validate_name(mission_id, "Pending invitation mission ID")
            _validate_name(position_id, "Pending invitation position ID")
        skills = _skill_map((skill.skill_name, skill.value) for skill in profile.skills)
        if available and not accepted:
            people[profile.id] = _Person(profile.role, skills, declined, pending_positions)
    return people


def _is_eligible(
    mission_id: MissionId, position_id: PositionId, slot: _Slot, person: _Person
) -> bool:
    invited_position = person.pending_positions.get(mission_id)
    return (
        slot.role == person.role
        and mission_id not in person.declined
        and (invited_position is None or invited_position == position_id)
        and all(
            name in person.skills and person.skills[name] >= minimum
            for name, minimum in slot.minimums.items()
        )
    )


def _prepare(
    missions: tuple[MatchMission, ...], crew_members: tuple[MatchCrewMember, ...]
) -> _Problem:
    try:
        slots = _snapshot_missions(missions)
        people = _snapshot_people(crew_members)
    except (AttributeError, TypeError) as exc:
        raise ValueError("Invalid mission or crew record") from exc

    by_role: dict[CrewRole, list[CrewMemberProfileId]] = defaultdict(list)
    for person_id in sorted(people):
        by_role[people[person_id].role].append(person_id)

    active: dict[MissionId, _Candidates] = {}
    for mission_id in sorted(slots):
        candidates = {
            position_id: tuple(
                person_id
                for person_id in by_role.get(slot.role, ())
                if _is_eligible(mission_id, position_id, slot, people[person_id])
            )
            for position_id, slot in sorted(slots[mission_id].items())
        }
        if _cover(candidates) is not None:
            active[mission_id] = candidates
    return _Problem(slots, people, active)


def _cover(candidates: _Candidates) -> _Team | None:
    """Cover all slots by finding a local augmenting path for each one."""
    team: _Team = {}
    owners: dict[CrewMemberProfileId, PositionId] = {}
    for first in sorted(candidates, key=lambda slot: (len(candidates[slot]), slot)):
        queue = deque([first])
        predecessors: dict[CrewMemberProfileId, PositionId] = {}
        free_person = None
        while queue and free_person is None:
            slot = queue.popleft()
            for person in candidates[slot]:
                if person in predecessors:
                    continue
                predecessors[person] = slot
                if person not in owners:
                    free_person = person
                    break
                # Each owned slot has one owner, so visiting people once also
                # ensures that each slot is queued at most once.
                queue.append(owners[person])
        if free_person is None:
            return None

        while free_person is not None:
            slot = predecessors[free_person]
            previous = team.get(slot)
            team[slot] = free_person
            owners[free_person] = slot
            free_person = previous
    return team


def _validate_schedule(problem: _Problem, schedule: _Schedule) -> None:
    used: set[CrewMemberProfileId] = set()
    for mission_id, team in schedule.items():
        if mission_id not in problem.active or team.keys() != problem.slots[mission_id].keys():
            raise RuntimeError(f"Invalid staffing for mission {mission_id}")
        for position_id, person_id in team.items():
            person = problem.people.get(person_id)
            slot = problem.slots[mission_id][position_id]
            if (
                person is None
                or person_id in used
                or not _is_eligible(mission_id, position_id, slot, person)
            ):
                raise RuntimeError(
                    f"Invalid crew assignment for {mission_id}, position {position_id}"
                )
            used.add(person_id)


def _recommendations(schedule: _Schedule) -> list[MissionRecommendation]:
    plan = []
    for mission_id, team in sorted(schedule.items()):
        positions = []
        for position_id, person_id in sorted(team.items()):
            position = PositionRecommendation()
            position.position_id = position_id
            position.crew_member_profile_id = person_id
            positions.append(position)
        mission = MissionRecommendation()
        mission.mission_id = mission_id
        mission.positions = tuple(positions)
        plan.append(mission)
    return plan


def _greedy_schedule(problem: _Problem) -> _Schedule:
    alternatives: Counter[CrewMemberProfileId] = Counter()
    priority = []
    for mission_id, candidates in problem.active.items():
        alternatives.update({person for pool in candidates.values() for person in pool})
        counts = [len(pool) for pool in candidates.values()]
        priority.append((min(counts), len(counts), sum(counts), mission_id))

    busy: set[CrewMemberProfileId] = set()
    schedule: _Schedule = {}
    for _, _, _, mission_id in sorted(priority):
        candidates = {
            slot: tuple(
                sorted(
                    (person for person in pool if person not in busy),
                    key=lambda person: (alternatives[person], person),
                )
            )
            for slot, pool in problem.active[mission_id].items()
        }
        team = _cover(candidates)
        if team is not None:
            schedule[mission_id] = team
            busy.update(team.values())
    _validate_schedule(problem, schedule)
    return schedule


def _prefix_count(demands: Iterable[int], supply: int) -> int:
    count = 0
    for demand in sorted(demands):
        if demand > supply:
            break
        supply -= demand
        count += 1
    return count


def _upper_bound(problem: _Problem) -> int:
    individual = len(problem.active)
    eligible: set[CrewMemberProfileId] = set()
    role_supply: dict[CrewRole, set[CrewMemberProfileId]] = defaultdict(set)
    role_demands: dict[CrewRole, list[int]] = defaultdict(list)
    forced_on: Counter[CrewMemberProfileId] = Counter()
    for mission_id, candidates in problem.active.items():
        demand: Counter[CrewRole] = Counter()
        forced: set[CrewMemberProfileId] = set()
        for position_id, pool in candidates.items():
            role = problem.slots[mission_id][position_id].role
            demand[role] += 1
            eligible.update(pool)
            role_supply[role].update(pool)
            if len(pool) == 1:
                forced.add(pool[0])

        forced_on.update(forced)
        for role, count in demand.items():
            role_demands[role].append(count)

    headcount = _prefix_count(map(len, problem.active.values()), len(eligible))
    # Missions with no demand for a role always fit that role's supply.
    roles = min(
        (
            individual - len(demands) + _prefix_count(demands, len(role_supply[role]))
            for role, demands in role_demands.items()
        ),
        default=individual,
    )
    # Two forced groups can overlap, so use the largest individual conflict.
    forced = individual - max(forced_on.values(), default=1) + 1
    return min(individual, headcount, roles, forced)


def _staffing_upper_bound(
    missions: tuple[MatchMission, ...], crew_members: tuple[MatchCrewMember, ...]
) -> int:
    return _upper_bound(_prepare(missions, crew_members))


def _greedy_match(
    missions: tuple[MatchMission, ...], crew_members: tuple[MatchCrewMember, ...]
) -> list[MissionRecommendation]:
    return _recommendations(_greedy_schedule(_prepare(missions, crew_members)))


def _solve_with_cp_sat(
    missions: tuple[MatchMission, ...],
    crew_members: tuple[MatchCrewMember, ...],
    initial_plan: list[MissionRecommendation],
    *,
    staffing_upper_bound: int,
    time_limit_seconds: float | None,
    target_optimality: float,
    _problem: _Problem | None = None,
) -> list[MissionRecommendation] | None:
    if not _should_solve(
        len(initial_plan), staffing_upper_bound, time_limit_seconds, target_optimality
    ):
        return None

    from ortools.sat.python import cp_model

    problem = _problem if _problem is not None else _prepare(missions, crew_members)
    initial = {
        mission.mission_id: {
            position.position_id: position.crew_member_profile_id
            for position in mission.positions
        }
        for mission in initial_plan
    }
    if len(initial) != len(initial_plan) or any(
        len(initial[mission.mission_id]) != len(mission.positions) for mission in initial_plan
    ):
        raise RuntimeError("The initial plan repeats a mission or position")
    _validate_schedule(problem, initial)

    model = cp_model.CpModel()
    selected: dict[MissionId, cp_model.IntVar] = {}
    assignments: dict[
        tuple[MissionId, PositionId], dict[CrewMemberProfileId, cp_model.IntVar]
    ] = {}
    by_person: dict[CrewMemberProfileId, list[cp_model.IntVar]] = defaultdict(list)
    for mission_id, candidates in problem.active.items():
        use_mission = model.new_bool_var("")
        selected[mission_id] = use_mission
        model.add_hint(use_mission, int(mission_id in initial))
        initial_team = initial.get(mission_id, {})
        for position_id, pool in candidates.items():
            position_vars = {}
            for person_id in pool:
                variable = model.new_bool_var("")
                position_vars[person_id] = variable
                by_person[person_id].append(variable)
                model.add_hint(variable, int(initial_team.get(position_id) == person_id))
            assignments[mission_id, position_id] = position_vars
            model.add(sum(position_vars.values()) == use_mission)
    for variables in by_person.values():
        model.add_at_most_one(variables)

    total = sum(selected.values())
    model.add_linear_constraint(total, len(initial_plan), staffing_upper_bound)
    model.maximize(total)
    if error := model.validate():
        raise RuntimeError(f"Invalid CP-SAT model: {error}")

    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 1
    solver.parameters.random_seed = 0
    solver.parameters.absolute_gap_limit = 0
    solver.parameters.relative_gap_limit = 0
    if time_limit_seconds is not None:
        solver.parameters.max_time_in_seconds = time_limit_seconds
    status = solver.solve(model)
    if status == cp_model.UNKNOWN:
        return None
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        raise RuntimeError(
            f"CP-SAT could not solve a model with a known feasible plan: {status.name}"
        )

    schedule: _Schedule = {}
    for mission_id, use_mission in selected.items():
        if not solver.boolean_value(use_mission):
            continue
        team = {}
        for position_id in problem.active[mission_id]:
            people = [
                person
                for person, variable in assignments[mission_id, position_id].items()
                if solver.boolean_value(variable)
            ]
            if len(people) != 1:
                raise RuntimeError(
                    f"CP-SAT returned invalid staffing for {mission_id}, position {position_id}"
                )
            team[position_id] = people[0]
        schedule[mission_id] = team

    _validate_schedule(problem, schedule)
    if not len(initial_plan) <= len(schedule) <= staffing_upper_bound:
        raise RuntimeError("CP-SAT returned a schedule outside the staffing bounds")
    return _recommendations(schedule)
