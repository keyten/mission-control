"""Input and output contracts for organization-wide crew matching."""

from .models import CrewMemberProfile, MissionId, MissionPosition, MissionRecommendation


class MatchMission:
    mission_id: MissionId
    open_positions: tuple[MissionPosition, ...]


class MatchCrewMember:
    profile: CrewMemberProfile
    has_pending_assignment: bool
    has_accepted_assignment: bool
    declined_mission_ids: frozenset[MissionId]


def match(
    missions: tuple[MatchMission, ...],
    crew_members: tuple[MatchCrewMember, ...],
    *,
    time_limit_seconds: float = 5.0,
    target_optimality: float = 0.95,
) -> list[MissionRecommendation]:
    ...


def _staffing_upper_bound(
    missions: tuple[MatchMission, ...], crew_members: tuple[MatchCrewMember, ...]
) -> int:
    ...


def _greedy_match(
    missions: tuple[MatchMission, ...], crew_members: tuple[MatchCrewMember, ...]
) -> list[MissionRecommendation]:
    ...


def _solve_with_cp_sat(
    missions: tuple[MatchMission, ...],
    crew_members: tuple[MatchCrewMember, ...],
    initial_plan: list[MissionRecommendation],
    *,
    staffing_upper_bound: int,
    time_limit_seconds: float,
    target_optimality: float,
) -> list[MissionRecommendation] | None:
    ...
