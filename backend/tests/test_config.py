from pathlib import Path
from pydantic import SecretStr, ValidationError
import pytest

from app.core.config import Settings


def write(dir: Path, name: str, value: str) -> None:
    (dir / name).write_text(value)


@pytest.fixture
def secrets(tmp_path: Path):
    d = tmp_path / "secrets"
    d.mkdir()
    return d


def test_env_file_is_anchored_to_backend_dir():
    """The worker/beat must resolve the same .env as the API regardless of the
    working directory each service is launched from."""
    env_files = Settings.model_config["env_file"]
    backend_env = Path(__file__).resolve().parents[1] / ".env"
    assert isinstance(env_files, tuple)
    assert backend_env in tuple(Path(p) for p in env_files)


def test_env_file_with_unknown_keys_still_loads(tmp_path: Path, secrets: Path, monkeypatch):
    """The .env is shared with Docker Compose and the optional modules, so it
    holds keys Settings doesn't declare (COMPOSE_PROFILES, FRONTEND_PORT,
    AGENTS_*). Unknown keys must be ignored, not abort startup."""
    monkeypatch.delenv("SECRET_KEY")
    env_file = tmp_path / ".env"
    env_file.write_text(
        "SECRET_KEY=from-env-file\n"
        "AGENTS_ENABLED=true\n"
        "COMPOSE_PROFILES=agents\n"
        "FRONTEND_PORT=3132\n"
    )

    settings = Settings(_env_file=str(env_file), _secrets_dir=str(secrets))

    assert settings.secret_key.get_secret_value() == "from-env-file"


def test_agent_settings_env_file_is_anchored_to_backend_dir():
    """Agents settings must resolve the same .env as the main Settings, so a
    worker started outside backend/ doesn't silently fall back to defaults."""
    from app.agents.config import AgentSettings

    env_files = AgentSettings.model_config["env_file"]
    backend_env = Path(__file__).resolve().parents[1] / ".env"
    assert isinstance(env_files, tuple)
    assert backend_env in tuple(Path(p) for p in env_files)


def test_oidc_secret_reads_from_secrets_dir(secrets: Path):
    write(secrets, "oidc_client_secret", "file-secret")

    settings = Settings(_secrets_dir=str(secrets))
    assert settings.oidc_client_secret.get_secret_value() == "file-secret"


def test_oidc_secret_strips_whitespace(secrets: Path):
    write(secrets, "oidc_client_secret", "  stripped-value  \n\n")

    settings = Settings(_secrets_dir=str(secrets))
    assert settings.oidc_client_secret.get_secret_value() == "stripped-value"


def test_oidc_secret_inline_when_no_file(secrets: Path):
    settings = Settings(
        oidc_client_secret="inline-secret",
        _secrets_dir=str(secrets),
    )

    assert settings.oidc_client_secret.get_secret_value() == "inline-secret"


def test_oidc_secret_default_when_no_file(secrets: Path):
    settings = Settings(_secrets_dir=str(secrets))

    assert settings.oidc_client_secret.get_secret_value() == ""


def test_multiple_secrets_dirs_merge(tmp_path: Path):
    d1, d2 = tmp_path / "d1", tmp_path / "d2"
    d1.mkdir()
    d2.mkdir()

    secrets = {
        d1: {
            "oidc_client_secret": "from-d1",
            "oidc_provider_name": "Provider D1",
        },
        d2: {
            "oidc_client_secret": "from-d2",
            "oidc_client_id": "from-d2",
        },
    }
    for directory, values in secrets.items():
        for name, value in values.items():
            write(directory, name, value)

    expectedSecrets = {**secrets[d1], **secrets[d2]}
    settings = Settings(_secrets_dir=[str(d1), str(d2)])

    for key, expectedValue in expectedSecrets.items():
        value = getattr(settings, key)
        if isinstance(value, SecretStr):
            value = value.get_secret_value()

        assert value == expectedValue


def test_local_auth_enabled_defaults_true(secrets: Path):
    settings = Settings(_secrets_dir=str(secrets))

    assert settings.local_auth_enabled is True


def test_local_auth_can_be_disabled_when_oidc_is_enabled(secrets: Path):
    settings = Settings(
        oidc_enabled=True,
        oidc_client_id="securo",
        oidc_discovery_url="https://id.example.com/.well-known/openid-configuration",
        local_auth_enabled=False,
        _secrets_dir=str(secrets),
    )

    assert settings.local_auth_enabled is False


def test_local_auth_disabled_requires_oidc(secrets: Path):
    with pytest.raises(ValidationError, match="LOCAL_AUTH_ENABLED=false requires a complete OIDC configuration"):
        Settings(local_auth_enabled=False, _secrets_dir=str(secrets))


def test_database_pool_limits_reject_values_that_disable_the_limit(secrets: Path):
    """A pool size of 0 with no overflow leaves the pool unbounded, the opposite
    of what an instance raising its limits asks for (#1901)."""
    with pytest.raises(ValidationError, match="db_pool_size"):
        Settings(db_pool_size=0, _secrets_dir=str(secrets))

    with pytest.raises(ValidationError, match="db_pool_size"):
        Settings(db_pool_size=-1, _secrets_dir=str(secrets))

    with pytest.raises(ValidationError, match="db_max_overflow"):
        Settings(db_max_overflow=-1, _secrets_dir=str(secrets))


def test_database_pool_size_without_overflow_is_allowed(secrets: Path):
    """Overflow 0 is a hard cap at DB_POOL_SIZE, a valid way to bound an
    instance, so it must keep loading."""
    settings = Settings(db_pool_size=3, db_max_overflow=0, _secrets_dir=str(secrets))

    assert (settings.db_pool_size, settings.db_max_overflow) == (3, 0)


def test_custom_plans_are_on_by_default_and_can_be_turned_off(monkeypatch):
    """An instance that sets nothing plans each call with its own values; off
    sends nothing and keeps the server's setting, the way out for an instance
    behind a connection pooler that refuses the parameter (#584)."""
    assert Settings(_env_file=None).db_force_custom_plans is True

    monkeypatch.setenv("DB_FORCE_CUSTOM_PLANS", "false")
    assert Settings(_env_file=None).db_force_custom_plans is False


@pytest.mark.parametrize(
    ("missing_field", "oidc_client_id", "oidc_discovery_url"),
    [
        (
            "OIDC_CLIENT_ID",
            "",
            "https://id.example.com/.well-known/openid-configuration",
        ),
        ("OIDC_DISCOVERY_URL", "securo", ""),
    ],
)
def test_local_auth_disabled_requires_complete_oidc_configuration(
    secrets: Path,
    missing_field: str,
    oidc_client_id: str,
    oidc_discovery_url: str,
):
    with pytest.raises(ValidationError, match=missing_field):
        Settings(
            oidc_enabled=True,
            oidc_client_id=oidc_client_id,
            oidc_discovery_url=oidc_discovery_url,
            local_auth_enabled=False,
            _secrets_dir=str(secrets),
        )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('"openid email profile groups"', "openid email profile groups"),
        ("'openid email profile groups'", "openid email profile groups"),
        ('  "openid email profile"  ', "openid email profile"),
        ("openid email profile", "openid email profile"),
        ("openid", "openid"),
    ],
)
def test_oidc_scopes_strips_surrounding_quotes(monkeypatch, raw: str, expected: str):
    """Deploy scripts that source the .env with a shell force users to quote
    values with spaces, and some panels keep those quotes in the value; the
    provider must still receive clean scope tokens (#887)."""
    monkeypatch.setenv("OIDC_SCOPES", raw)

    assert Settings(_env_file=None).oidc_scopes == expected


def test_empty_frontend_url_uses_frontend_port(monkeypatch):
    """docker-compose.yml passes FRONTEND_URL empty when unset (no nested
    default, which podman-compose < 1.6.0 mangles: #1162) plus FRONTEND_PORT."""
    monkeypatch.setenv("FRONTEND_URL", "")
    monkeypatch.setenv("FRONTEND_PORT", "3132")

    assert Settings(_env_file=None).frontend_url == "http://localhost:3132"


def test_set_frontend_url_is_used_as_is(monkeypatch):
    monkeypatch.setenv("FRONTEND_URL", "https://securo.example.com")
    monkeypatch.setenv("FRONTEND_PORT", "3132")

    assert Settings(_env_file=None).frontend_url == "https://securo.example.com"


def test_empty_managed_instance_reads_as_off(monkeypatch):
    """MANAGED_INSTANCE with no value documents the key without setting it: an
    empty string has to mean the default (off), not abort the boot (ADR 0045)."""
    monkeypatch.setenv("MANAGED_INSTANCE", "")

    assert Settings(_env_file=None).managed_instance is False


def test_managed_instance_reads_true(monkeypatch):
    monkeypatch.setenv("MANAGED_INSTANCE", "true")

    assert Settings(_env_file=None).managed_instance is True


EMAIL_COMPOSE_KEYS = (
    "EMAIL_ENABLED",
    "EMAIL_PROVIDER",
    "RESEND_API_KEY",
    "RESEND_API_URL",
    "SMTP_HOST",
    "SMTP_PORT",
    "SMTP_SECURITY",
    "SMTP_USERNAME",
    "SMTP_PASSWORD",
    "EMAIL_FROM",
    "PASSWORD_RESET_TOKEN_MINUTES",
    "FIRST_ACCESS_TOKEN_MINUTES",
)


def test_first_access_lifetime_must_be_positive(monkeypatch):
    monkeypatch.setenv("FIRST_ACCESS_TOKEN_MINUTES", "0")
    with pytest.raises(ValueError, match="FIRST_ACCESS_TOKEN_MINUTES"):
        Settings(_env_file=None)


def test_first_access_lasts_longer_than_recovery_by_default():
    settings = Settings(_env_file=None)
    assert settings.first_access_token_minutes > settings.password_reset_token_minutes


@pytest.mark.parametrize("compose_file", ["docker-compose.yml", "docker-compose.prod.yml"])
def test_compose_forwards_every_email_setting(compose_file: str):
    """A setting the container never receives silently keeps the code default:
    an .env with EMAIL_PROVIDER=resend booted as smtp and stopped on the
    missing SMTP_HOST. Both compose files forward every email key, and the
    provider keeps its own default instead of pinning one."""
    compose = Path(__file__).resolve().parents[2] / compose_file
    text = compose.read_text()
    block = text[text.index("x-backend-env: &backend-env") : text.index("\nx-backend-base:")]
    for key in EMAIL_COMPOSE_KEYS:
        assert f"\n  {key}: ${{{key}:-" in block, f"{compose_file} does not forward {key}"
    assert "\n  EMAIL_PROVIDER: ${EMAIL_PROVIDER:-smtp}" in block
    assert "\n  RESEND_API_URL: ${RESEND_API_URL:-https://api.resend.com}" in block


@pytest.mark.parametrize("compose_file", ["docker-compose.yml", "docker-compose.prod.yml"])
def test_compose_forwards_every_pluggy_webhook_setting(compose_file: str):
    """Without these the webhook route never mounts in a compose install, and
    the rotation switch never reaches the container that answers Pluggy."""
    compose = Path(__file__).resolve().parents[2] / compose_file
    text = compose.read_text()
    block = text[text.index("x-backend-env: &backend-env") : text.index("\nx-backend-base:")]
    assert "\n  PLUGGY_WEBHOOK_SECRET: ${PLUGGY_WEBHOOK_SECRET:-}" in block
    assert "\n  PLUGGY_WEBHOOK_SECRET_PREVIOUS: ${PLUGGY_WEBHOOK_SECRET_PREVIOUS:-}" in block
    assert "\n  PLUGGY_WEBHOOK_ROTATING: ${PLUGGY_WEBHOOK_ROTATING:-false}" in block
