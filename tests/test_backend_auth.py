"""Auth contracts exercised against mocked persistence, SQLite, and a local role-gated probe.

Signup, sign-in and refresh return an access and refresh JWT for a session.
The JWT fixtures use HS256 with MISSION_CONTROL_JWT_SECRET.
"""

import base64
import hashlib
import hmac
import json
from datetime import UTC, datetime
from inspect import signature
from sqlite3 import IntegrityError
from types import SimpleNamespace
from unittest.mock import DEFAULT, Mock, patch

import pytest

from mission_control import backend, db
from mission_control.models import OrganizationSettings, SkillDefinition, User


USERNAME = "flight-user"
PASSWORD = "correct horse battery staple"
STORED_HASH = db.PasswordHash("stored-test-hash")
USER_ID = "bb999f6d-b814-49b9-ad8e-fe5be9fc219e"
UNKNOWN_USER_ID = "b3db10c4-8d17-445e-bd06-a54dc278a10d"
ORGANIZATION_ID = "9426a27d-eba1-4250-a09a-e6c02aab7d74"
OTHER_ORGANIZATION_ID = "7e3221b4-d6b5-489f-b525-7e602e9cee61"
SIGNING_KEY = b"mission-control-test-only-signing-key"
OTHER_SIGNING_KEY = b"different-test-only-signing-key"


@pytest.fixture
def auth_db(director):
    def find_user(_tx, organization_id, user_id):
        if (organization_id, user_id) == (director.organization_id, director.id):
            return director
        return None

    with patch.multiple(
        db,
        autospec=True,
        transaction=DEFAULT,
        create_organization=DEFAULT,
        create_user=DEFAULT,
        get_credentials=DEFAULT,
        get_user=DEFAULT,
        create_auth_session=DEFAULT,
        get_auth_session=DEFAULT,
        rotate_auth_session=DEFAULT,
    ) as mocks:
        store = SimpleNamespace(**mocks)
        store.tx = store.transaction.return_value.__enter__.return_value
        store.get_credentials.return_value = None
        store.get_user.side_effect = find_user
        store.get_auth_session.return_value = ("test-refresh-id", int(datetime.now(UTC).timestamp()) + 7200)
        yield store


@pytest.fixture(autouse=True)
def jwt_secret(monkeypatch):
    monkeypatch.setenv("MISSION_CONTROL_JWT_SECRET", SIGNING_KEY.decode("ascii"))


@pytest.fixture
def director():
    user = User()
    user.id = USER_ID
    user.organization_id = ORGANIZATION_ID
    user.role = "director"
    user.username = USERNAME
    return user


@pytest.fixture
def settings():
    skill = SkillDefinition()
    skill.name = "navigation"
    skill.min_value = 0
    skill.max_value = 5
    settings = OrganizationSettings()
    settings.crew_size = 2
    settings.crew_roles = ("pilot", "medic")
    settings.approval_steps = ("review", "clearance")
    settings.available_skills = (skill,)
    return settings


def _credentials(user):
    credentials = db.StoredCredentials()
    credentials.user = user
    credentials.password_hash = STORED_HASH
    return credentials


def _assert_context(context, user):
    assert isinstance(context, backend.AuthContext)
    assert (context.user_id, context.organization_id, context.role) == (
        user.id,
        user.organization_id,
        user.role,
    )


@pytest.fixture
def signup_db(tmp_path, monkeypatch):
    monkeypatch.setenv(db.DATABASE_PATH_ENV, str(tmp_path / "signup.sqlite3"))
    db.initialize()


def test_signup_persists_an_organization_and_director(signup_db, settings):
    tokens = backend.signup_director(USERNAME, PASSWORD, settings)

    with db.transaction() as tx:
        credentials = db.get_credentials(tx, USERNAME)
        assert credentials is not None
        director = credentials.user
        row = tx.connection.execute(
            "SELECT approval_steps FROM organizations WHERE id = ?",
            (director.organization_id,),
        ).fetchone()

    assert director.role == "director"
    assert backend._verify_password(PASSWORD, credentials.password_hash)
    assert row is not None
    assert json.loads(row[0]) == ["review", "clearance"]
    _assert_token_pair(tokens, director)


def test_signup_rolls_back_all_records_if_commit_fails(signup_db, settings):
    with db.transaction(write=True) as tx:
        # Defer the forced failure until both signup inserts have run.
        tx.connection.execute("""
            CREATE TABLE signup_commit_probe (
                user_id TEXT NOT NULL REFERENCES users(id) DEFERRABLE INITIALLY DEFERRED
            )
        """)
        tx.connection.execute("""
            CREATE TRIGGER fail_signup_commit
            AFTER INSERT ON users
            BEGIN
                INSERT INTO signup_commit_probe (user_id) VALUES ('missing-user');
            END
        """)
    with pytest.raises(IntegrityError, match="FOREIGN KEY constraint failed"):
        backend.signup_director(USERNAME, PASSWORD, settings)

    with db.transaction() as tx:
        assert tx.connection.execute("SELECT id FROM organizations").fetchall() == []
        assert tx.connection.execute("SELECT id FROM users").fetchall() == []
        assert tx.connection.execute("SELECT id FROM auth_sessions").fetchall() == []


@pytest.mark.parametrize(
    ("username", "password"),
    [("", PASSWORD), ("   ", PASSWORD), (USERNAME, ""), (USERNAME, "   ")],
    ids=["empty-username", "blank-username", "empty-password", "blank-password"],
)
def test_signup_rejects_blank_credentials(auth_db, settings, username, password):
    with pytest.raises(backend.ValidationError):
        backend.signup_director(username, password, settings)

    auth_db.create_organization.assert_not_called()
    auth_db.create_user.assert_not_called()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("crew_size", 0),
        ("crew_size", 1.5),
        ("crew_size", True),
        ("crew_roles", ("pilot", "pilot")),
        ("crew_roles", ("pilot", "")),
        ("approval_steps", ("review", "review")),
        ("approval_steps", ("review", "")),
    ],
    ids=[
        "zero-crew-size",
        "fractional-crew-size",
        "boolean-crew-size",
        "duplicate-crew-role",
        "blank-crew-role",
        "duplicate-approval-step",
        "blank-approval-step",
    ],
)
def test_signup_rejects_invalid_organization_settings(auth_db, settings, field, value):
    setattr(settings, field, value)

    with pytest.raises(backend.ValidationError):
        backend.signup_director(USERNAME, PASSWORD, settings)

    auth_db.create_organization.assert_not_called()
    auth_db.create_user.assert_not_called()


@pytest.mark.parametrize(("minimum", "maximum"), [(6, 5), (0.5, 5), (0, False)])
def test_signup_rejects_invalid_skill_ranges(auth_db, settings, minimum, maximum):
    skill = settings.available_skills[0]
    skill.min_value = minimum
    skill.max_value = maximum

    with pytest.raises(backend.ValidationError):
        backend.signup_director(USERNAME, PASSWORD, settings)

    auth_db.create_organization.assert_not_called()
    auth_db.create_user.assert_not_called()


def test_signup_rejects_a_username_already_registered_in_another_organization(
    auth_db, director, settings, monkeypatch
):
    director.organization_id = OTHER_ORGANIZATION_ID
    auth_db.get_credentials.return_value = _credentials(director)
    auth_db.create_user.side_effect = IntegrityError("UNIQUE constraint failed: users.username")
    issue_token = Mock()
    monkeypatch.setattr(backend, "_start_session", issue_token)

    with pytest.raises(backend.ConflictError):
        backend.signup_director(USERNAME, PASSWORD, settings)

    issue_token.assert_not_called()


@pytest.mark.parametrize("role", ["director", "mission_lead", "crew_member"])
def test_signin_issues_tokens_for_the_stored_account(auth_db, director, monkeypatch, role):
    director.role = role
    auth_db.get_credentials.return_value = _credentials(director)
    verify_password = Mock(return_value=True)
    monkeypatch.setattr(backend, "_verify_password", verify_password)

    tokens = backend.signin(USERNAME, PASSWORD)

    auth_db.get_credentials.assert_called_once_with(auth_db.tx, USERNAME)
    verify_password.assert_called_once_with(PASSWORD, STORED_HASH)
    _assert_token_pair(tokens, director)


@pytest.mark.parametrize("known_username", [True, False], ids=["wrong-password", "unknown-user"])
def test_signin_rejects_invalid_credentials(auth_db, director, monkeypatch, known_username):
    if known_username:
        auth_db.get_credentials.return_value = _credentials(director)
    verify_password = Mock(return_value=False)
    issue_token = Mock()
    monkeypatch.setattr(backend, "_verify_password", verify_password)
    monkeypatch.setattr(backend, "_start_session", issue_token)

    with pytest.raises(backend.AuthenticationError):
        backend.signin(USERNAME, "incorrect password")

    if known_username:
        verify_password.assert_called_once_with("incorrect password", STORED_HASH)
    issue_token.assert_not_called()


def test_password_hashes_are_salted_and_verify_only_the_correct_password():
    first = backend._hash_password(PASSWORD)
    second = backend._hash_password(PASSWORD)

    assert isinstance(first, str) and first != PASSWORD
    assert isinstance(second, str) and second != PASSWORD
    assert first != second
    assert backend._verify_password(PASSWORD, first) is True
    assert backend._verify_password(PASSWORD, second) is True
    assert backend._verify_password(PASSWORD + "!", first) is False


def _base64url(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _jwt_signature(message, key):
    return _base64url(hmac.digest(key, message.encode("ascii"), hashlib.sha256))


def _signed_token(claims, key=SIGNING_KEY):
    header = _base64url(b'{"alg":"HS256","typ":"JWT"}')
    payload = _base64url(json.dumps(claims).encode("utf-8"))
    message = f"{header}.{payload}"
    return f"{message}.{_jwt_signature(message, key)}"


def _assert_token_claims(token, user, token_type):
    assert isinstance(token, str)
    header, payload, token_signature = token.split(".")
    assert token_signature == _jwt_signature(f"{header}.{payload}", SIGNING_KEY)
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    assert claims["sub"] == user.id
    assert claims["organization_id"] == user.organization_id
    assert claims["role"] == user.role
    assert claims["token_type"] == token_type
    assert type(claims["exp"]) in (int, float)
    assert claims["exp"] > datetime.now(UTC).timestamp()
    return claims


def _assert_token_pair(tokens, user):
    access = _assert_token_claims(tokens.access_token, user, "access")
    refresh = _assert_token_claims(tokens.refresh_token, user, "refresh")
    assert access["exp"] < refresh["exp"]


@pytest.fixture
def jwt_claims(director):
    return {
        "sub": director.id,
        "organization_id": director.organization_id,
        "role": director.role,
        "token_type": "access",
        "exp": int(datetime.now(UTC).timestamp()) + 3600,
        "sid": "test-session",
        "jti": "test-refresh-id",
    }


def test_issue_access_token_signs_the_account_claims(director, jwt_claims):
    tokens = backend._issue_token_pair(director, "test-session", "test-refresh-id", jwt_claims["exp"])
    claims = _assert_token_claims(tokens.access_token, director, "access")
    assert claims["sid"] == tokens.session_id == "test-session"


def test_authenticate_looks_up_the_user_in_the_claimed_organization(auth_db, director, jwt_claims):
    context = backend._authenticate(_signed_token(jwt_claims))

    auth_db.get_user.assert_called_once_with(auth_db.tx, ORGANIZATION_ID, USER_ID)
    _assert_context(context, director)


@pytest.mark.parametrize("token", ["", "invalid.jwt"])
def test_authenticate_rejects_malformed_tokens(token):
    with pytest.raises(backend.AuthenticationError):
        backend._authenticate(token)


def test_authenticate_rejects_an_untrusted_signature(auth_db, jwt_claims):
    token = _signed_token(jwt_claims, key=OTHER_SIGNING_KEY)

    with pytest.raises(backend.AuthenticationError):
        backend._authenticate(token)


@pytest.mark.parametrize("claim", ["sub", "organization_id", "role", "token_type", "exp", "sid", "jti"])
def test_authenticate_requires_claims_even_when_the_signature_is_valid(
    auth_db, jwt_claims, claim
):
    del jwt_claims[claim]

    with pytest.raises(backend.AuthenticationError):
        backend._authenticate(_signed_token(jwt_claims))


@pytest.mark.parametrize(
    ("claim", "value"),
    [
        ("sub", 1),
        ("organization_id", []),
        ("role", "unknown"),
        ("token_type", "refresh"),
        ("exp", "later"),
        ("exp", 0),
    ],
    ids=[
        "non-string-user", "non-string-org", "unknown-role", "refresh-token", "bad-exp", "expired"
    ],
)
def test_authenticate_rejects_invalid_claim_values(auth_db, jwt_claims, claim, value):
    jwt_claims[claim] = value

    with pytest.raises(backend.AuthenticationError):
        backend._authenticate(_signed_token(jwt_claims))


@pytest.mark.parametrize(
    "claims",
    [
        {"sub": UNKNOWN_USER_ID},
        {"organization_id": OTHER_ORGANIZATION_ID},
        {"role": "mission_lead"},
    ],
    ids=["missing-user", "wrong-organization", "stale-role"],
)
def test_authenticate_requires_current_organization_membership_and_role(
    auth_db, jwt_claims, claims
):
    jwt_claims.update(claims)

    with pytest.raises(backend.AuthenticationError):
        backend._authenticate(_signed_token(jwt_claims))

    auth_db.get_user.assert_called_once_with(
        auth_db.tx, jwt_claims["organization_id"], jwt_claims["sub"]
    )


def test_refresh_renews_access_after_expiry_for_the_same_account(auth_db, director, jwt_claims):
    expired_access = _signed_token({**jwt_claims, "exp": 0})
    refresh_token = _signed_token({**jwt_claims, "token_type": "refresh"})

    with pytest.raises(backend.AuthenticationError):
        backend._authenticate(expired_access)

    renewed = backend.refresh_access_token(refresh_token)

    _assert_token_pair(renewed, director)
    assert renewed.refresh_token != refresh_token
    assert _assert_token_claims(renewed.refresh_token, director, "refresh")["sid"] == jwt_claims["sid"]
    _assert_context(backend._authenticate(renewed.access_token), director)


@pytest.mark.parametrize(
    ("overrides", "key"),
    [
        ({"token_type": "access"}, SIGNING_KEY),
        ({"exp": 0}, SIGNING_KEY),
        ({}, OTHER_SIGNING_KEY),
        ({"sub": UNKNOWN_USER_ID}, SIGNING_KEY),
        ({"organization_id": OTHER_ORGANIZATION_ID}, SIGNING_KEY),
        ({"role": "mission_lead"}, SIGNING_KEY),
    ],
    ids=[
        "access-token",
        "expired",
        "bad-signature",
        "missing-user",
        "wrong-organization",
        "stale-role",
    ],
)
def test_refresh_rejects_invalid_tokens(auth_db, jwt_claims, overrides, key):
    token = _signed_token({**jwt_claims, "token_type": "refresh", **overrides}, key)

    with pytest.raises(backend.AuthenticationError):
        backend.refresh_access_token(token)


def _role_probe():
    operation = Mock()

    class Probe:
        @staticmethod
        def run(token: backend.AccessToken, value: str, *, flag: bool = False):
            return operation(token, value, flag=flag, auth=backend._current_auth())

    decorated = backend._RequireRole("director", "mission_lead")(Probe)
    return decorated.run, operation


@pytest.mark.parametrize("role", ["director", "mission_lead"])
def test_require_role_binds_verified_context_and_preserves_the_token_first_call(monkeypatch, role):
    context = backend.AuthContext()
    context.user_id = USER_ID
    context.organization_id = ORGANIZATION_ID
    context.role = role
    authenticate = Mock(return_value=context)
    monkeypatch.setattr(backend, "_authenticate", authenticate)
    run, operation = _role_probe()

    assert list(signature(run).parameters) == ["token", "value", "flag"]
    assert run("valid-token", "probe", flag=True) is operation.return_value

    authenticate.assert_called_once_with("valid-token")
    operation.assert_called_once_with("valid-token", "probe", flag=True, auth=context)
    with pytest.raises(backend.AuthenticationError):
        backend._current_auth()


def test_require_role_denies_a_valid_account_with_a_disallowed_role(
    auth_db, director, jwt_claims
):
    run, operation = _role_probe()
    director.role = jwt_claims["role"] = "crew_member"

    with pytest.raises(backend.AuthorizationError):
        run(_signed_token(jwt_claims), "probe")

    operation.assert_not_called()


@pytest.mark.parametrize("invalid_token", ["missing", "other-organization"])
def test_require_role_denies_calls_without_verified_membership(
    auth_db, jwt_claims, invalid_token
):
    run, operation = _role_probe()
    token = ""
    if invalid_token == "other-organization":
        token = _signed_token({**jwt_claims, "organization_id": OTHER_ORGANIZATION_ID})

    with pytest.raises(backend.AuthenticationError):
        run(token, "probe")

    operation.assert_not_called()


def test_require_role_requires_a_token_argument():
    run, operation = _role_probe()

    with pytest.raises(TypeError):
        run(value="probe")

    operation.assert_not_called()


def test_require_role_clears_the_context_after_an_operation_raises(monkeypatch):
    context = backend.AuthContext()
    context.user_id = USER_ID
    context.organization_id = ORGANIZATION_ID
    context.role = "director"
    monkeypatch.setattr(backend, "_authenticate", Mock(return_value=context))
    run, operation = _role_probe()
    failure = RuntimeError("probe failed")
    operation.side_effect = failure

    with pytest.raises(RuntimeError) as error:
        run("valid-token", "probe")

    assert error.value is failure
    operation.assert_called_once_with("valid-token", "probe", flag=False, auth=context)
    with pytest.raises(backend.AuthenticationError):
        backend._current_auth()


def test_current_auth_requires_an_active_context():
    with pytest.raises(backend.AuthenticationError):
        backend._current_auth()
