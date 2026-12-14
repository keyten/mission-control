"""Interactive Mission Control terminal menus."""

import sys
from collections.abc import Callable
from functools import partial

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Column, Table
from rich.text import Text

from . import backend
from .cli_session import Session
from .models import (
    ApprovalStep,
    Assignment,
    AssignmentState,
    CrewRole,
    CrewSkill,
    MinimumSkill,
    Mission,
    MissionId,
    MissionState,
    OrganizationSettings,
    PositionRequirements,
    SkillDefinition,
    SkillName,
    User,
    UserRole,
)

_ROLE_NAMES: dict[UserRole, str] = {
    "director": "Director",
    "mission_lead": "Mission lead",
    "crew_member": "Crew member",
}
_MISSION_STATES: tuple[MissionState, ...] = (
    "created", "pending_assignments", "pending_approval", "approved", "rejected"
)
_ASSIGNMENT_STATES: tuple[AssignmentState, ...] = ("created", "accepted", "rejected", "cancelled")
_STAFFING_STATES = ("created", "pending_assignments")


def _label(value: str) -> str:
    return value.replace("_", " ").capitalize()


def _mission_status(mission: Mission) -> str:
    if mission.state == "pending_approval":
        return mission.approval_step or "Initial approval"
    return _label(mission.state)


def _skill_summary(skills: tuple[CrewSkill, ...]) -> str:
    return ", ".join(f"{skill.skill_name} {skill.value}" for skill in skills) or "None"


def _minimum_skill_summary(requirements: PositionRequirements) -> str:
    return ", ".join(
        f"{skill.skill_name} >= {skill.min_value}" for skill in requirements.min_skills
    ) or "None"


def _credentials(*, confirm: bool = False) -> tuple[str, str]:
    return (
        typer.prompt("Username"),
        typer.prompt("Password", hide_input=sys.stdin.isatty(), confirmation_prompt=confirm),
    )


def _organization_settings() -> OrganizationSettings:
    settings = OrganizationSettings()
    settings.crew_size = typer.prompt("Crew size", type=int, default=1)
    roles = typer.prompt("Crew roles (comma-separated)")
    settings.crew_roles = tuple(CrewRole(role.strip()) for role in roles.split(","))
    steps = typer.prompt(
        "Approval steps in order (comma-separated, optional)", default="", show_default=False
    )
    settings.approval_steps = (
        tuple(ApprovalStep(step.strip()) for step in steps.split(",")) if steps else ()
    )
    skills: list[SkillDefinition] = []
    while name := typer.prompt("Skill name (Enter to finish)", default="", show_default=False):
        skill = SkillDefinition()
        skill.name = SkillName(name)
        skill.min_value = typer.prompt("Minimum value", type=int)
        skill.max_value = typer.prompt("Maximum value", type=int)
        skills.append(skill)
    settings.available_skills = tuple(skills)
    return settings


class Terminal:
    def __init__(self, session: Session) -> None:
        self.session = session
        self.console = Console()

    def run(self) -> None:
        if not self.session.persistent:
            self.console.print("System credential store unavailable. Sign-in lasts for this terminal.")
        while True:
            try:
                user = self.session.call(backend.get_current_user) if self.session.tokens else None
            except backend.AuthenticationError:
                self.console.print("Your saved session expired or is no longer valid. Sign in again.")
                user = None

            if user is None:
                heading = "Sign in or create an organization"
                actions = [
                    ("Sign in", self._sign_in),
                    ("Sign up as director", self._sign_up),
                ]
            else:
                heading = f"{user.username}  |  {_ROLE_NAMES[user.role]}"
                actions = [("View organization", self._show_organization)]
                match user.role:
                    case "director":
                        actions.extend([
                            (
                                "Create mission lead",
                                partial(self._create_account, backend.create_mission_lead),
                            ),
                            (
                                "Create crew member",
                                partial(self._create_account, backend.create_crew_member),
                            ),
                            ("List organization users", self._list_users),
                            (
                                "List organization missions",
                                partial(self._list_missions, director=True),
                            ),
                        ])
                    case "mission_lead":
                        actions.extend([
                            ("List my missions", self._list_missions),
                            ("Create mission", self._create_mission),
                        ])
                    case "crew_member":
                        actions.extend([
                            ("List my assignments", self._list_assignments),
                            ("View or set up my crew profile", self._crew_profile),
                        ])
                actions.append(("Sign out", self._sign_out))

            self.console.print(Panel(Text(heading), title="Mission Control", border_style="cyan"))
            choice = self._menu([label for label, _ in actions], back="Exit")
            if choice == 0:
                return

            _, action = actions[choice - 1]
            try:
                self._perform(action)
            except backend.AuthenticationError as error:
                message = (
                    "Your session expired or is no longer valid. Sign in again."
                    if user else str(error)
                )
                self.console.print(message, style="red", markup=False)

    def _select(self, prompt: str, count: int, *, back: str = "Back") -> int:
        self.console.print(f"  [cyan]0[/cyan]  {back}")
        while True:
            choice = typer.prompt(prompt, type=int)
            if 0 <= choice <= count:
                return choice
            self.console.print("Choose one of the listed actions.", style="yellow")

    def _menu(self, labels: list[str], *, prompt: str = "Select an action", back: str = "Back") -> int:
        for number, label in enumerate(labels, 1):
            self.console.print(Text.assemble((f"  {number}", "cyan"), f"  {label}"))
        return self._select(prompt, len(labels), back=back)

    def _browse[Record, Filter](
        self,
        title: str,
        *,
        fetch: Callable[[Filter | None], list[Record]],
        filters: dict[Filter, str],
        filter_label: str,
        headers: tuple[str, ...],
        row: Callable[[Record], tuple[str, ...]],
        detail: Callable[[Record], None] | None = None,
    ) -> None:
        selected_filter: Filter | None = None
        while True:
            records = fetch(selected_filter)
            scope = filters[selected_filter] if selected_filter is not None else "All"
            if records:
                table = Table(title=f"{title} ({scope})")
                if detail is not None:
                    table.add_column("#", justify="right", style="cyan")
                for header in headers:
                    table.add_column(header, overflow="fold")
                for number, record in enumerate(records, 1):
                    fields = [Text(value) for value in row(record)]
                    if detail is not None:
                        fields.insert(0, Text(str(number)))
                    table.add_row(*fields)
                self.console.print(table)
            else:
                self.console.print(f"{title} ({scope})  No matches.")

            filter_choice = len(records) + 1 if detail is not None else 1
            self.console.print(f"  [cyan]{filter_choice}[/cyan]  Filter by {filter_label}")
            prompt = "Select an action" if detail is None else "Select an action or row"
            choice = self._select(prompt, filter_choice)
            if choice == 0:
                return
            if choice == filter_choice:
                options = list(filters)
                choice = self._menu(["All", *filters.values()], prompt=f"Select {filter_label}")
                if choice != 0:
                    selected_filter = None if choice == 1 else options[choice - 2]
            elif detail is not None:
                self._perform(partial(detail, records[choice - 1]))

    def _perform(self, action: Callable[[], None]) -> None:
        try:
            action()
        except backend.AuthenticationError:
            raise
        except backend.BackendError as error:
            self.console.print(str(error), style="red", markup=False)

    def _sign_in(self) -> None:
        self.session.sign_in(backend.signin(*_credentials()))

    def _sign_up(self) -> None:
        username, password = _credentials(confirm=True)
        self.console.print("Organization settings are permanent after signup.")
        self.session.sign_in(backend.signup_director(username, password, _organization_settings()))

    def _sign_out(self) -> None:
        self.session.sign_out()
        self.console.print("Signed out.")

    def _create_account(self, create: Callable[[backend.AccessToken, str, str], User]) -> None:
        user = self.session.call(create, *_credentials(confirm=True))
        self.console.print(
            f"Created {_ROLE_NAMES[user.role].lower()} {user.username}.", markup=False
        )

    def _show_organization(self) -> None:
        organization = self.session.call(backend.get_organization)
        settings = organization.settings
        skills = ", ".join(
            f"{skill.name} ({skill.min_value} to {skill.max_value})"
            for skill in settings.available_skills
        )
        table = Table(show_header=False, title="Organization")
        table.add_row("ID", Text(organization.id))
        table.add_row("Crew size", str(settings.crew_size))
        table.add_row("Crew roles", Text(", ".join(settings.crew_roles) or "None"))
        table.add_row("Approval steps", Text(", ".join(settings.approval_steps) or "None"))
        table.add_row("Available skills", Text(skills or "None"))
        self.console.print(table)

    def _list_users(self) -> None:
        self._browse(
            "Organization users",
            fetch=lambda role: self.session.call(backend.list_users, role=role),
            filters=_ROLE_NAMES,
            filter_label="role",
            headers=("Username", "Role", "Status"),
            row=lambda user: (user.username, _ROLE_NAMES[user.role], "Disabled" if user.disabled else "Active"),
            detail=self._user_detail,
        )

    def _user_detail(self, user: User) -> None:
        if user.role == "director":
            return
        action = "Restore" if user.disabled else "Disable"
        if typer.confirm(f"{action} this account?"):
            self.session.call(backend.set_user_disabled, user.id, disabled=not user.disabled)
            self.console.print("Account restored." if user.disabled else "Account disabled.")

    def _list_missions(self, *, director: bool = False) -> None:
        list_missions = backend.list_organization_missions if director else backend.list_missions
        self._browse(
            "Organization missions" if director else "My missions",
            fetch=lambda state: self.session.call(list_missions, state=state),
            filters={
                state: "In review" if state == "pending_approval" else _label(state)
                for state in _MISSION_STATES
            },
            filter_label="status",
            headers=("Mission ID", "Status"),
            row=lambda mission: (mission.id, _mission_status(mission)),
            detail=lambda mission: self._mission_detail(mission.id, director=director),
        )

    def _show_mission(self, mission: Mission) -> None:
        self.console.print(Text(f"Mission {mission.id}", style="bold"))
        self.console.print(f"Status  {_mission_status(mission)}", markup=False)
        positions = Table(
            "#", Column("Position ID", overflow="fold"), "Role",
            Column("Minimum skills", overflow="fold"), title="Positions",
        )
        for number, position in enumerate(mission.positions, 1):
            positions.add_row(
                str(number), Text(position.id), Text(position.role),
                Text(_minimum_skill_summary(position)),
            )
        self.console.print(positions)

    def _mission_detail(self, mission_id: MissionId, *, director: bool) -> None:
        get_mission = backend.get_organization_mission if director else backend.get_mission
        list_assignments = (
            backend.list_organization_mission_assignments
            if director else backend.list_mission_assignments
        )
        while True:
            mission = self.session.call(get_mission, mission_id)
            assignments = self.session.call(list_assignments, mission_id)
            self._show_mission(mission)
            if director:
                self.console.print(f"Mission lead ID  {mission.mission_lead_id}", markup=False)
            self._show_mission_assignments(mission, assignments)

            actions: list[tuple[str, Callable[[], None]]] = []
            if director and mission.state == "pending_approval":
                actions = [
                    ("Approve current step", partial(self._review_mission, mission, approve=True)),
                    ("Reject mission", partial(self._review_mission, mission, approve=False)),
                ]
            elif not director and mission.state in _STAFFING_STATES:
                actions = [
                    ("Invite crew manually", partial(self._manual_assignment, mission, assignments)),
                    ("Run Auto Matcher", partial(self._recommend_crew, mission, assignments)),
                ]
                pending = [assignment for assignment in assignments if assignment.state == "created"]
                if pending:
                    actions.append(
                        ("Withdraw an invitation", partial(self._withdraw_assignment, mission, pending))
                    )
            choice = self._menu([label for label, _ in actions])
            if choice == 0:
                return
            self._perform(actions[choice - 1][1])

    def _show_mission_assignments(self, mission: Mission, assignments: list[Assignment]) -> None:
        if not assignments:
            self.console.print("No assignments for this mission.")
            return
        positions = {position.id: number for number, position in enumerate(mission.positions, 1)}
        table = Table(
            Column("Assignment ID", overflow="fold"), "Position #",
            Column("Crew profile ID", overflow="fold"), "Status", title="Assignments",
        )
        for assignment in assignments:
            table.add_row(
                Text(assignment.id),
                str(positions[assignment.position_id]),
                Text(assignment.crew_member_profile_id),
                _label(assignment.state),
            )
        self.console.print(table)

    def _review_mission(self, mission: Mission, *, approve: bool) -> None:
        settings = self.session.call(backend.get_organization).settings
        target_index = mission.next_approval_index(settings)
        if approve:
            if not typer.confirm("Approve the current step?"):
                return
            mission = self.session.call(backend.approve_mission, mission.id, target_index)
            message = (
                "Mission approved."
                if mission.state == "approved"
                else f"Approval recorded. Next step is {_mission_status(mission)}."
            )
        else:
            if not typer.confirm("Reject this mission and cancel its assignments?"):
                return
            self.session.call(backend.reject_mission, mission.id, target_index)
            message = "Mission rejected and assignments cancelled."
        self.console.print(message, markup=False)

    def _withdraw_assignment(self, mission: Mission, pending: list[Assignment]) -> None:
        positions = {position.id: number for number, position in enumerate(mission.positions, 1)}
        choice = self._menu([
            f"Position {positions[item.position_id]}  |  Crew profile {item.crew_member_profile_id}"
            for item in pending
        ], prompt="Select an invitation to withdraw")
        if choice and typer.confirm("Withdraw this invitation?"):
            self.session.call(backend.withdraw_assignment, mission.id, pending[choice - 1].id)
            self.console.print("Invitation withdrawn.")

    def _choose_role(self, settings: OrganizationSettings, prompt: str) -> CrewRole | None:
        if not settings.crew_roles:
            self.console.print("The organization has no crew roles configured.")
            return None
        choice = self._menu(list(settings.crew_roles), prompt=prompt, back="Cancel")
        return settings.crew_roles[choice - 1] if choice else None

    def _skill_values(self, settings: OrganizationSettings) -> list[tuple[SkillName, int]]:
        if settings.available_skills:
            self.console.print("Press Enter to skip a skill.")
        values = []
        for skill in settings.available_skills:
            while True:
                entered = typer.prompt(
                    f"{skill.name} ({skill.min_value} to {skill.max_value})",
                    default="",
                    show_default=False,
                )
                if not entered.strip():
                    break
                try:
                    value = int(entered)
                except ValueError:
                    pass
                else:
                    if skill.min_value <= value <= skill.max_value:
                        values.append((skill.name, value))
                        break
                self.console.print("Enter a whole number within the displayed range.", style="yellow")
        return values

    def _create_mission(self) -> None:
        settings = self.session.call(backend.get_organization).settings
        positions = []
        for number in range(1, settings.crew_size + 1):
            role = self._choose_role(
                settings, f"Select a role for position {number} of {settings.crew_size}"
            )
            if role is None:
                return
            minimums = []
            for name, value in self._skill_values(settings):
                minimum = MinimumSkill()
                minimum.skill_name = name
                minimum.min_value = value
                minimums.append(minimum)
            position = PositionRequirements()
            position.role = role
            position.min_skills = tuple(minimums)
            positions.append(position)
        if typer.confirm("Create this mission with these permanent position requirements?"):
            mission = self.session.call(backend.create_mission, tuple(positions))
            self.console.print(f"Created mission {mission.id}.", markup=False)

    def _manual_assignment(self, mission: Mission, assignments: list[Assignment]) -> None:
        filled = {
            assignment.position_id for assignment in assignments if assignment.state == "accepted"
        }
        positions = [
            (number, position) for number, position in enumerate(mission.positions, 1)
            if position.id not in filled
        ]
        if not positions:
            self.console.print("Every position is staffed.")
            return
        choice = self._menu(
            [f"Position {number}  {position.role}" for number, position in positions],
            prompt="Select an open position",
        )
        if choice == 0:
            return
        _, position = positions[choice - 1]
        candidates = self.session.call(backend.list_eligible_crew, mission.id, position.id)
        if not candidates:
            self.console.print("No eligible crew for this position.")
            return
        table = Table("#", "Username", Column("Skills", overflow="fold"), title="Eligible crew")
        for number, candidate in enumerate(candidates, 1):
            table.add_row(
                str(number), Text(candidate.username), Text(_skill_summary(candidate.profile.skills))
            )
        self.console.print(table)
        choice = self._select("Select a crew member", len(candidates))
        if choice:
            candidate = candidates[choice - 1]
            if typer.confirm("Send an assignment to the selected crew member?"):
                self.session.call(
                    backend.send_assignment, mission.id, position.id, candidate.profile.id
                )
                self.console.print(f"Sent assignment to {candidate.username}.", markup=False)

    def _recommend_crew(self, mission: Mission, assignments: list[Assignment]) -> None:
        self.console.print("Running Auto Matcher across the organization…")
        recommendation = self.session.call(backend.recommend_crew, mission.id)
        if recommendation is None:
            self.console.print(
                "Auto Matcher found no recommendation for this mission. You can still invite crew manually."
            )
            return

        positions = {
            position.id: (number, position) for number, position in enumerate(mission.positions, 1)
        }
        pending = {
            (assignment.position_id, assignment.crew_member_profile_id)
            for assignment in assignments if assignment.state == "created"
        }
        table = Table("Position #", "Role", "Recommended crew", title="Auto Matcher recommendation")
        usernames = {}
        new_invitations = []
        for entry in recommendation.positions:
            number, position = positions[entry.position_id]
            profile_id = entry.crew_member_profile_id
            if (entry.position_id, profile_id) in pending:
                table.add_row(str(number), Text(position.role), Text(f"{profile_id}\nInvitation pending"))
                continue
            new_invitations.append(entry)
            if profile_id not in usernames:
                candidates = self.session.call(backend.list_eligible_crew, mission.id, position.id)
                usernames.update((candidate.profile.id, candidate.username) for candidate in candidates)
            username = usernames.get(profile_id, profile_id)
            table.add_row(str(number), Text(position.role), Text(username))
        self.console.print(table)
        if not new_invitations or not typer.confirm("Send new recommended assignments?"):
            return

        sent = 0
        for entry in new_invitations:
            try:
                self.session.call(
                    backend.send_assignment, mission.id, entry.position_id,
                    entry.crew_member_profile_id,
                )
            except (backend.ConflictError, backend.NotFoundError, backend.ValidationError) as error:
                number, _ = positions[entry.position_id]
                self.console.print(f"Position {number}  {error}", style="red", markup=False)
            else:
                sent += 1
        self.console.print(f"Sent {sent} of {len(new_invitations)} recommended assignments.")

    def _crew_profile(self) -> None:
        while True:
            profile = self.session.call(backend.get_crew_profile)
            if profile is None:
                self.console.print("Your crew role and skills are permanent after profile setup.")
                if self._menu(["Set up crew profile"]) == 0:
                    return
                self._create_crew_profile()
                continue

            committed = bool(self.session.call(backend.list_assignments, state="accepted"))
            table = Table(show_header=False, title="My crew profile")
            table.add_row("Role", Text(profile.role))
            table.add_row("Skills", Text(_skill_summary(profile.skills)))
            table.add_row("Availability", "Available" if profile.available else "Unavailable")
            self.console.print(table)
            actions = [] if committed else ["Set unavailable" if profile.available else "Set available"]
            if committed:
                self.console.print("Availability is locked while you have an accepted assignment.")
            if self._menu(actions) == 0:
                return
            self._perform(partial(self._set_availability, not profile.available))

    def _create_crew_profile(self) -> None:
        settings = self.session.call(backend.get_organization).settings
        role = self._choose_role(settings, "Select your crew role")
        if role is None:
            return
        skills = []
        for name, value in self._skill_values(settings):
            skill = CrewSkill()
            skill.skill_name = name
            skill.value = value
            skills.append(skill)
        available = typer.confirm("Are you available for missions?", default=True)
        if typer.confirm("Create this crew profile?"):
            self.session.call(backend.create_crew_profile, role, tuple(skills), available=available)
            self.console.print("Crew profile created.")

    def _set_availability(self, available: bool) -> None:
        self.session.call(backend.set_availability, available)
        self.console.print("You are now available." if available else "You are now unavailable.")

    def _list_assignments(self) -> None:
        self._browse(
            "My assignments",
            fetch=lambda state: self.session.call(backend.list_assignments, state=state),
            filters={state: _label(state) for state in _ASSIGNMENT_STATES},
            filter_label="status",
            headers=("Assignment ID", "Mission ID", "Status"),
            row=lambda assignment: (assignment.id, assignment.mission_id, _label(assignment.state)),
            detail=self._assignment_detail,
        )

    def _assignment_detail(self, assignment: Assignment) -> None:
        mission = self.session.call(backend.get_assigned_mission, assignment.id)
        self._show_mission(mission)
        position_number = next(
            number for number, position in enumerate(mission.positions, 1)
            if position.id == assignment.position_id
        )
        self.console.print(
            f"Assignment {assignment.id}  |  Position {position_number}  |  {_label(assignment.state)}",
            markup=False,
        )
        actions = []
        if assignment.state == "created" and mission.state in _STAFFING_STATES:
            actions = ["Accept assignment", "Decline assignment"]
        elif assignment.state == "accepted" and mission.state == "pending_assignments":
            actions = ["Withdraw acceptance"]
        choice = self._menu(actions)
        if choice and typer.confirm(f"{actions[choice - 1]}?"):
            accept = actions[choice - 1] == "Accept assignment"
            operation = backend.accept_assignment if accept else backend.reject_assignment
            self.session.call(operation, assignment.id)
            self.console.print("Assignment accepted." if accept else "Assignment declined.")
