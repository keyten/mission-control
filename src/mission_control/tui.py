"""Interactive Mission Control terminal menus."""

import sys
from collections.abc import Callable
from functools import partial

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from . import backend
from .cli_session import Session
from .models import ApprovalStep, CrewRole, OrganizationSettings, SkillDefinition, SkillName, User

_ROLE_NAMES = {
    "director": "Director",
    "mission_lead": "Mission lead",
    "crew_member": "Crew member",
}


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
                        ])
                    case "mission_lead":
                        actions.append(("List my missions", self._list_missions))
                    case "crew_member":
                        actions.append(("List my assignments", self._list_assignments))
                actions.append(("Sign out", self._sign_out))

            self.console.print(Panel(Text(heading), title="Mission Control", border_style="cyan"))
            for number, (label, _) in enumerate(actions, 1):
                self.console.print(f"  [cyan]{number}[/cyan]  {label}")
            self.console.print("  [cyan]0[/cyan]  Exit")
            choice = typer.prompt("Select an action", type=int)
            if choice == 0:
                return
            if not 1 <= choice <= len(actions):
                self.console.print("Choose one of the listed actions.", style="yellow")
                continue

            _, action = actions[choice - 1]
            try:
                action()
            except backend.AuthenticationError as error:
                message = (
                    "Your session expired or is no longer valid. Sign in again." if user else str(error)
                )
                self.console.print(message, style="red", markup=False)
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
        users = self.session.call(backend.list_users)
        table = Table("Username", "Role", title="Organization users")
        for user in users:
            table.add_row(Text(user.username), _ROLE_NAMES[user.role])
        self.console.print(table)

    def _list_missions(self) -> None:
        missions = self.session.call(backend.list_missions)
        if not missions:
            self.console.print("You have no missions.")
            return
        table = Table("Mission ID", "Status", title="My missions")
        for mission in missions:
            table.add_row(mission.id, mission.state.replace("_", " "))
        self.console.print(table)

    def _list_assignments(self) -> None:
        assignments = self.session.call(backend.list_assignments)
        if not assignments:
            self.console.print("You have no assignments.")
            return
        table = Table("Assignment ID", "Mission ID", "Status", title="My assignments")
        for assignment in assignments:
            table.add_row(assignment.id, assignment.mission_id, assignment.state)
        self.console.print(table)
