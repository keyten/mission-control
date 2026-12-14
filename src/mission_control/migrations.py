"""Ordered SQLite migrations for Mission Control."""

from collections.abc import Callable
from sqlite3 import Connection


def _initial_schema(connection: Connection) -> None:
    """Reserve the first migration for the empty prototype database."""


def _prototype_schema(connection: Connection) -> None:
    # Execute statements individually so DDL and user_version share the caller's transaction.
    statements = (
        """
        CREATE TABLE organizations (
            id TEXT PRIMARY KEY,
            crew_size INTEGER NOT NULL CHECK (crew_size > 0),
            crew_roles TEXT NOT NULL CHECK (json_valid(crew_roles) AND json_type(crew_roles) = 'array'),
            approval_steps TEXT NOT NULL
                CHECK (json_valid(approval_steps) AND json_type(approval_steps) = 'array'),
            available_skills TEXT NOT NULL
                CHECK (json_valid(available_skills) AND json_type(available_skills) = 'array')
        ) STRICT
        """,
        """
        CREATE TABLE users (
            id TEXT PRIMARY KEY,
            organization_id TEXT NOT NULL REFERENCES organizations(id) ON DELETE RESTRICT,
            role TEXT NOT NULL CHECK (role IN ('director', 'mission_lead', 'crew_member')),
            username TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL
        ) STRICT
        """,
        "CREATE INDEX users_by_organization ON users (organization_id)",
        """
        CREATE UNIQUE INDEX users_one_director_per_organization
        ON users (organization_id) WHERE role = 'director'
        """,
        """
        CREATE TABLE crew_member_profiles (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL UNIQUE REFERENCES users(id) ON DELETE RESTRICT,
            role TEXT NOT NULL,
            available INTEGER NOT NULL CHECK (available IN (0, 1)),
            skills TEXT NOT NULL CHECK (json_valid(skills) AND json_type(skills) = 'array')
        ) STRICT
        """,
        """
        CREATE TABLE missions (
            id TEXT PRIMARY KEY,
            organization_id TEXT NOT NULL REFERENCES organizations(id) ON DELETE RESTRICT,
            mission_lead_id TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
            state TEXT NOT NULL CHECK (
                state IN ('created', 'pending_assignments', 'pending_approval', 'approved', 'rejected')
            ),
            approval_step TEXT CHECK (approval_step IS NULL OR state = 'pending_approval'),
            positions TEXT NOT NULL CHECK (json_valid(positions) AND json_type(positions) = 'array')
        ) STRICT
        """,
        "CREATE INDEX missions_by_organization ON missions (organization_id)",
        "CREATE INDEX missions_by_mission_lead ON missions (mission_lead_id)",
        """
        CREATE TABLE assignments (
            id TEXT PRIMARY KEY,
            mission_id TEXT NOT NULL REFERENCES missions(id) ON DELETE RESTRICT,
            position_id TEXT NOT NULL,
            crew_member_profile_id TEXT NOT NULL
                REFERENCES crew_member_profiles(id) ON DELETE RESTRICT,
            state TEXT NOT NULL CHECK (state IN ('created', 'accepted', 'rejected', 'cancelled')),
            UNIQUE (crew_member_profile_id, mission_id)
        ) STRICT
        """,
        "CREATE INDEX assignments_by_mission ON assignments (mission_id)",
        """
        CREATE UNIQUE INDEX assignments_one_accepted_per_crew_member
        ON assignments (crew_member_profile_id) WHERE state = 'accepted'
        """,
        """
        CREATE UNIQUE INDEX assignments_one_accepted_per_position
        ON assignments (position_id) WHERE state = 'accepted'
        """,
        """
        CREATE TRIGGER organizations_validate_settings
        AFTER INSERT ON organizations
        BEGIN
            SELECT RAISE(ABORT, 'Crew roles and approval steps must each be distinct strings')
            WHERE EXISTS (
                SELECT 1 FROM json_each(NEW.crew_roles)
                GROUP BY type, value HAVING type <> 'text' OR count(*) > 1
            ) OR EXISTS (
                SELECT 1 FROM json_each(NEW.approval_steps)
                GROUP BY type, value HAVING type <> 'text' OR count(*) > 1
            );

            SELECT RAISE(ABORT, 'Skill definitions require a name and ordered integer bounds')
            WHERE EXISTS (
                SELECT 1 FROM json_each(NEW.available_skills) AS skill
                WHERE CASE
                    WHEN skill.type <> 'object' THEN 1
                    ELSE json_type(skill.value, '$.name') IS NOT 'text'
                      OR json_type(skill.value, '$.min_value') IS NOT 'integer'
                      OR json_type(skill.value, '$.max_value') IS NOT 'integer'
                      OR (skill.value ->> '$.min_value') > (skill.value ->> '$.max_value')
                END
            );

            SELECT RAISE(ABORT, 'Skill definitions must have distinct names')
            WHERE EXISTS (
                SELECT 1 FROM json_each(NEW.available_skills)
                GROUP BY value ->> '$.name' HAVING count(*) > 1
            );
        END
        """,
        """
        CREATE TRIGGER organizations_keep_settings
        BEFORE UPDATE OF crew_size, crew_roles, approval_steps, available_skills ON organizations
        WHEN NEW.crew_size IS NOT OLD.crew_size
          OR NEW.crew_roles IS NOT OLD.crew_roles
          OR NEW.approval_steps IS NOT OLD.approval_steps
          OR NEW.available_skills IS NOT OLD.available_skills
        BEGIN
            SELECT RAISE(ABORT, 'Organization settings are immutable');
        END
        """,
        """
        CREATE TRIGGER users_keep_organization
        BEFORE UPDATE OF organization_id ON users
        WHEN NEW.organization_id IS NOT OLD.organization_id
        BEGIN
            SELECT RAISE(ABORT, 'User organization is immutable');
        END
        """,
        """
        CREATE TRIGGER users_preserve_profile_and_mission_roles
        BEFORE UPDATE OF role ON users
        WHEN (OLD.role = 'crew_member' AND NEW.role IS NOT OLD.role AND EXISTS (
            SELECT 1 FROM crew_member_profiles WHERE user_id = OLD.id
        )) OR (OLD.role = 'mission_lead' AND NEW.role IS NOT OLD.role AND EXISTS (
            SELECT 1 FROM missions WHERE mission_lead_id = OLD.id
        ))
        BEGIN
            SELECT RAISE(ABORT, 'User role is referenced by a crew profile or mission');
        END
        """,
        """
        CREATE TRIGGER crew_member_profiles_validate
        AFTER INSERT ON crew_member_profiles
        BEGIN
            SELECT RAISE(ABORT, 'Crew profile requires a crew member and an organization crew role')
            WHERE NOT EXISTS (
                SELECT 1 FROM users AS user
                JOIN organizations AS org ON org.id = user.organization_id
                CROSS JOIN json_each(org.crew_roles) AS role
                WHERE user.id = NEW.user_id AND user.role = 'crew_member' AND role.value = NEW.role
            );

            SELECT RAISE(ABORT, 'Crew skills require a skill name and integer value')
            WHERE EXISTS (
                SELECT 1 FROM json_each(NEW.skills) AS skill
                WHERE CASE
                    WHEN skill.type <> 'object' THEN 1
                    ELSE json_type(skill.value, '$.skill_name') IS NOT 'text'
                      OR json_type(skill.value, '$.value') IS NOT 'integer'
                END
            );

            SELECT RAISE(ABORT, 'Crew skills must be within the organization skill taxonomy')
            WHERE EXISTS (
                SELECT 1 FROM users AS user
                JOIN organizations AS org ON org.id = user.organization_id
                CROSS JOIN json_each(NEW.skills) AS skill
                WHERE user.id = NEW.user_id AND NOT EXISTS (
                    SELECT 1 FROM json_each(org.available_skills) AS definition
                    WHERE (definition.value ->> '$.name') = (skill.value ->> '$.skill_name')
                      AND (skill.value ->> '$.value') BETWEEN
                          (definition.value ->> '$.min_value') AND (definition.value ->> '$.max_value')
                )
            );

            SELECT RAISE(ABORT, 'Crew skills must have distinct names')
            WHERE EXISTS (
                SELECT 1 FROM json_each(NEW.skills)
                GROUP BY value ->> '$.skill_name' HAVING count(*) > 1
            );
        END
        """,
        """
        CREATE TRIGGER crew_member_profiles_keep_user_role_and_skills
        BEFORE UPDATE OF user_id, role, skills ON crew_member_profiles
        WHEN NEW.user_id IS NOT OLD.user_id OR NEW.role IS NOT OLD.role OR NEW.skills IS NOT OLD.skills
        BEGIN
            SELECT RAISE(ABORT, 'Crew profile user, role, and skills are immutable');
        END
        """,
        """
        CREATE TRIGGER missions_validate_positions
        AFTER INSERT ON missions
        BEGIN
            SELECT RAISE(ABORT, 'Mission position count must match the organization crew size')
            WHERE json_array_length(NEW.positions) <> (
                SELECT crew_size FROM organizations WHERE id = NEW.organization_id
            );

            SELECT RAISE(ABORT, 'Mission positions require an ID, role, and minimum skills array')
            WHERE EXISTS (
                SELECT 1 FROM json_each(NEW.positions) AS position
                WHERE CASE
                    WHEN position.type <> 'object' THEN 1
                    ELSE json_type(position.value, '$.id') IS NOT 'text'
                      OR json_type(position.value, '$.role') IS NOT 'text'
                      OR json_type(position.value, '$.min_skills') IS NOT 'array'
                END
            );

            SELECT RAISE(ABORT, 'Mission positions must use organization crew roles')
            WHERE EXISTS (
                SELECT 1 FROM organizations AS org
                CROSS JOIN json_each(NEW.positions) AS position
                WHERE org.id = NEW.organization_id AND NOT EXISTS (
                    SELECT 1 FROM json_each(org.crew_roles) AS role
                    WHERE role.value = (position.value ->> '$.role')
                )
            );

            SELECT RAISE(ABORT, 'Position minimum skills require a skill name and integer minimum')
            WHERE EXISTS (
                SELECT 1 FROM json_each(NEW.positions) AS position
                CROSS JOIN json_each(position.value, '$.min_skills') AS skill
                WHERE CASE
                    WHEN skill.type <> 'object' THEN 1
                    ELSE json_type(skill.value, '$.skill_name') IS NOT 'text'
                      OR json_type(skill.value, '$.min_value') IS NOT 'integer'
                END
            );

            SELECT RAISE(ABORT, 'Position minimum skills must be within the organization skill taxonomy')
            WHERE EXISTS (
                SELECT 1 FROM organizations AS org
                CROSS JOIN json_each(NEW.positions) AS position
                CROSS JOIN json_each(position.value, '$.min_skills') AS skill
                WHERE org.id = NEW.organization_id AND NOT EXISTS (
                    SELECT 1 FROM json_each(org.available_skills) AS definition
                    WHERE (definition.value ->> '$.name') = (skill.value ->> '$.skill_name')
                      AND (skill.value ->> '$.min_value') BETWEEN
                          (definition.value ->> '$.min_value') AND (definition.value ->> '$.max_value')
                )
            );

            SELECT RAISE(ABORT, 'Position minimum skills must have distinct names')
            WHERE EXISTS (
                SELECT 1 FROM json_each(NEW.positions) AS position
                CROSS JOIN json_each(position.value, '$.min_skills') AS skill
                GROUP BY position.key, skill.value ->> '$.skill_name'
                HAVING count(*) > 1
            );

            SELECT RAISE(ABORT, 'Mission position IDs must be globally unique')
            WHERE EXISTS (
                SELECT 1 FROM json_each(NEW.positions)
                GROUP BY value ->> '$.id' HAVING count(*) > 1
            ) OR EXISTS (
                SELECT 1 FROM missions AS mission
                CROSS JOIN json_each(mission.positions) AS existing
                WHERE mission.id <> NEW.id AND (existing.value ->> '$.id') IN (
                    SELECT value ->> '$.id' FROM json_each(NEW.positions)
                )
            );
        END
        """,
        """
        CREATE TRIGGER missions_keep_organization_and_positions
        BEFORE UPDATE OF organization_id, positions ON missions
        WHEN NEW.organization_id IS NOT OLD.organization_id OR NEW.positions IS NOT OLD.positions
        BEGIN
            SELECT RAISE(ABORT, 'Mission organization and positions are immutable');
        END
        """,
    )
    for statement in statements:
        connection.execute(statement)

    # SQLite CHECK constraints cannot query other tables or expand JSON arrays.
    # SQLite also requires a separate trigger for each event.
    for event, event_clause in (
        ("insert", "INSERT"),
        ("update", "UPDATE OF mission_lead_id, approval_step"),
    ):
        connection.execute(f"""
            CREATE TRIGGER missions_validate_references_on_{event}
            AFTER {event_clause} ON missions
            BEGIN
                SELECT RAISE(ABORT, 'Mission lead must belong to the mission organization')
                WHERE NOT EXISTS (
                    SELECT 1 FROM users
                    WHERE id = NEW.mission_lead_id AND role = 'mission_lead'
                      AND organization_id = NEW.organization_id
                );

                SELECT RAISE(ABORT, 'Mission approval step must be configured by the organization')
                WHERE NEW.approval_step IS NOT NULL AND NOT EXISTS (
                    SELECT 1 FROM organizations AS org
                    CROSS JOIN json_each(org.approval_steps) AS step
                    WHERE org.id = NEW.organization_id AND step.value = NEW.approval_step
                );
            END
        """)

    _assignment_reference_triggers(connection)


def _assignment_reference_triggers(connection: Connection) -> None:
    for event, event_clause in (
        ("insert", "INSERT"),
        ("update", "UPDATE OF mission_id, position_id, crew_member_profile_id"),
    ):
        connection.execute(f"""
            CREATE TRIGGER assignments_validate_references_on_{event}
            AFTER {event_clause} ON assignments
            BEGIN
                SELECT RAISE(ABORT, 'Assignment position must belong to the mission')
                WHERE NOT EXISTS (
                    SELECT 1 FROM missions AS mission
                    CROSS JOIN json_each(mission.positions) AS position
                    WHERE mission.id = NEW.mission_id AND (position.value ->> '$.id') = NEW.position_id
                );

                SELECT RAISE(ABORT, 'Assignment crew member must belong to the mission organization')
                WHERE NOT EXISTS (
                    SELECT 1 FROM missions AS mission
                    JOIN users AS user ON user.organization_id = mission.organization_id
                    JOIN crew_member_profiles AS profile ON profile.user_id = user.id
                    WHERE mission.id = NEW.mission_id AND profile.id = NEW.crew_member_profile_id
                );
            END
        """)


def _revocable_sessions(connection: Connection) -> None:
    connection.execute(
        "ALTER TABLE users ADD COLUMN disabled INTEGER NOT NULL DEFAULT 0 CHECK (disabled IN (0, 1))"
    )
    connection.execute("""
        CREATE TABLE auth_sessions (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            refresh_id TEXT NOT NULL,
            expires_at INTEGER NOT NULL
        ) STRICT
    """)
    connection.execute("CREATE INDEX auth_sessions_by_user ON auth_sessions (user_id)")
    connection.execute("CREATE INDEX auth_sessions_by_expiry ON auth_sessions (expires_at)")


def _expiring_invitations(connection: Connection) -> None:
    connection.execute("ALTER TABLE assignments RENAME TO original_assignments")
    connection.execute("""
        CREATE TABLE assignments (
            id TEXT PRIMARY KEY,
            mission_id TEXT NOT NULL REFERENCES missions(id) ON DELETE RESTRICT,
            position_id TEXT NOT NULL,
            crew_member_profile_id TEXT NOT NULL
                REFERENCES crew_member_profiles(id) ON DELETE RESTRICT,
            state TEXT NOT NULL CHECK (state IN ('created', 'accepted', 'rejected', 'cancelled')),
            expires_at INTEGER NOT NULL DEFAULT (unixepoch() + 7 * 24 * 60 * 60)
        ) STRICT
    """)
    connection.execute("""
        INSERT INTO assignments (id, mission_id, position_id, crew_member_profile_id, state)
        SELECT id, mission_id, position_id, crew_member_profile_id, state FROM original_assignments
    """)
    connection.execute("DROP TABLE original_assignments")
    for statement in (
        "CREATE INDEX assignments_by_mission ON assignments (mission_id)",
        """CREATE UNIQUE INDEX assignments_one_per_crew_member_per_mission
           ON assignments (crew_member_profile_id, mission_id) WHERE state <> 'cancelled'""",
        """CREATE UNIQUE INDEX assignments_one_accepted_per_crew_member
           ON assignments (crew_member_profile_id) WHERE state = 'accepted'""",
        """CREATE UNIQUE INDEX assignments_one_accepted_per_position
           ON assignments (position_id) WHERE state = 'accepted'""",
    ):
        connection.execute(statement)
    _assignment_reference_triggers(connection)
    connection.execute("""
        CREATE VIEW assignment_status AS
        SELECT id, mission_id, position_id, crew_member_profile_id,
            CASE WHEN state = 'created' AND expires_at <= unixepoch() THEN 'cancelled'
                 ELSE state END AS state
        FROM assignments
    """)


def _record_rejection_step(connection: Connection) -> None:
    connection.execute("""
        ALTER TABLE missions ADD COLUMN rejected_at_index INTEGER
            CHECK (rejected_at_index IS NULL OR (state = 'rejected' AND rejected_at_index >= 0))
    """)


_MIGRATIONS: tuple[Callable[[Connection], None], ...] = (
    _initial_schema, _prototype_schema, _revocable_sessions, _expiring_invitations,
    _record_rejection_step,
)


def migrate(connection: Connection) -> None:
    """Apply pending migrations in a transaction controlled by the caller."""
    (current_version,) = connection.execute("PRAGMA user_version").fetchone()
    if not 0 <= current_version <= len(_MIGRATIONS):
        raise RuntimeError(f"Unsupported database schema version {current_version}")

    for version, migration in enumerate(_MIGRATIONS[current_version:], start=current_version + 1):
        migration(connection)
        connection.execute(f"PRAGMA user_version = {version}")
