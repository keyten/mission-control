"""Shared setup for tests that use the public backend with SQLite."""

from dataclasses import dataclass

import pytest

from mission_control import backend, db
from mission_control.models import OrganizationSettings, SkillDefinition, User


@dataclass(frozen=True)
class BackendAccount:
    user: User
    token: backend.AccessToken


@pytest.fixture
def backend_db(tmp_path, monkeypatch):
    database_path = tmp_path / "backend.sqlite3"
    monkeypatch.setenv(db.DATABASE_PATH_ENV, str(database_path))
    monkeypatch.setenv(backend.JWT_SECRET_ENV, "mission-control-integration-test-key")
    db.initialize()
    assert database_path.is_file()


@pytest.fixture
def create_organization(backend_db):
    def create(username, *, crew_size=2, approval_steps=(), skills=None):
        if skills is None:
            skills = {"navigation": (0, 5), "radio": (1, 4)}
        definitions = []
        for name, (minimum, maximum) in skills.items():
            definition = SkillDefinition()
            definition.name = name
            definition.min_value = minimum
            definition.max_value = maximum
            definitions.append(definition)

        settings = OrganizationSettings()
        settings.crew_size = crew_size
        settings.crew_roles = ("pilot", "medic")
        settings.approval_steps = approval_steps
        settings.available_skills = tuple(definitions)
        return backend.signup_director(username, "director integration password", settings)

    return create


@pytest.fixture
def create_account(backend_db):
    def create(director_token, username, role):
        provision = {
            "mission_lead": backend.create_mission_lead,
            "crew_member": backend.create_crew_member,
        }[role]
        password = "provisioned integration password"
        user = provision(director_token, username, password)
        return BackendAccount(user, backend.signin(username, password).access_token)

    return create
