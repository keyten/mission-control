"""Shared type declarations with UUIDs represented as strings."""

from typing import Literal, NewType

OrganizationId = NewType("OrganizationId", str)
UserId = NewType("UserId", str)
CrewMemberProfileId = NewType("CrewMemberProfileId", str)
MissionId = NewType("MissionId", str)
PositionId = NewType("PositionId", str)
AssignmentId = NewType("AssignmentId", str)

CrewRole = NewType("CrewRole", str)
ApprovalStep = NewType("ApprovalStep", str)
SkillName = NewType("SkillName", str)

type UserRole = Literal["director", "mission_lead", "crew_member"]
type MissionState = Literal[
    "created", "pending_assignments", "pending_approval", "approved", "rejected"
]
type AssignmentState = Literal["created", "accepted", "rejected", "cancelled"]
type SkillValue = int


class SkillDefinition:
    name: SkillName
    min_value: SkillValue
    max_value: SkillValue


class OrganizationSettings:
    crew_size: int
    crew_roles: tuple[CrewRole, ...]
    approval_steps: tuple[ApprovalStep, ...]
    available_skills: tuple[SkillDefinition, ...]


class Organization:
    id: OrganizationId
    settings: OrganizationSettings


class User:
    id: UserId
    organization_id: OrganizationId
    role: UserRole
    username: str
    disabled: bool = False


class CrewSkill:
    skill_name: SkillName
    value: SkillValue


class CrewMemberProfile:
    id: CrewMemberProfileId
    user_id: UserId
    role: CrewRole
    available: bool
    skills: tuple[CrewSkill, ...]


class CrewCandidate:
    profile: CrewMemberProfile
    username: str


class MinimumSkill:
    skill_name: SkillName
    min_value: SkillValue


class PositionRequirements:
    role: CrewRole
    min_skills: tuple[MinimumSkill, ...]


class MissionPosition(PositionRequirements):
    id: PositionId


class Mission:
    id: MissionId
    organization_id: OrganizationId
    mission_lead_id: UserId
    state: MissionState
    approval_step: ApprovalStep | None
    positions: tuple[MissionPosition, ...]
    rejected_at_index: int | None = None

    def next_approval_index(self, settings: OrganizationSettings) -> int:
        """For a mission under review, len(approval_steps) means final approval."""
        if self.approval_step is None:
            return 0
        return settings.approval_steps.index(self.approval_step) + 1


class Assignment:
    id: AssignmentId
    mission_id: MissionId
    position_id: PositionId
    crew_member_profile_id: CrewMemberProfileId
    state: AssignmentState


class PositionRecommendation:
    position_id: PositionId
    crew_member_profile_id: CrewMemberProfileId


class MissionRecommendation:
    """Suggested crew for every open position in one mission."""

    mission_id: MissionId
    positions: tuple[PositionRecommendation, ...]
