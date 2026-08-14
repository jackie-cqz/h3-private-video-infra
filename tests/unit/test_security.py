"""Focused M1 authentication, rate-limit, startup and redaction checks."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest

from app.core.auth import CredentialError, CredentialStore, TokenRecord
from app.core.config import Environment, ResultStorageMode, RuntimeSettings
from app.core.errors import APIError, ErrorCode
from app.core.limits import TokenBucketLimiter
from app.core.redaction import UnsafeAuditValue, configure_safe_logging
from app.security.startup_checks import StartupCheckRunner, build_m1_startup_checks
from app.main import create_app


SECRET = base64.urlsafe_b64encode(b"s" * 32).decode("ascii").rstrip("=")
TOKEN = f"h3p.primary.{SECRET}"


def _store() -> CredentialStore:
    return CredentialStore(
        [TokenRecord.from_secret(kid="primary", owner_id="owner", secret=SECRET)]
    )


def test_valid_token_authenticates_and_raw_secret_is_not_stored() -> None:
    store = _store()
    context = store.authenticate(TOKEN)

    assert context.owner_id == "owner"
    assert context.kid == "primary"
    assert TOKEN.encode() not in repr(store.snapshot()).encode()


@pytest.mark.parametrize("token", ["", "Bearer nope", "h3p.primary.too-short"])
def test_invalid_tokens_use_one_stable_unauthenticated_error(token: str) -> None:
    with pytest.raises(APIError) as error:
        _store().authenticate(token)
    assert error.value.code is ErrorCode.AUTH_REQUIRED


def test_rate_limiter_is_bounded_and_returns_retry_after() -> None:
    limiter = TokenBucketLimiter(capacity=1, refill_per_second=1, max_keys=2)
    limiter.require("primary")

    with pytest.raises(APIError) as error:
        limiter.require("primary")
    assert error.value.code is ErrorCode.RATE_LIMITED
    assert int(error.value.headers["Retry-After"]) >= 1


def test_m1_startup_checks_pass_for_single_process_test_configuration() -> None:
    checks = build_m1_startup_checks(
        RuntimeSettings(environment=Environment.TEST),
        _store(),
        environ={},
    )
    results = StartupCheckRunner(checks).run()
    assert all(result.passed for result in results)


def test_allowlist_audit_logger_rejects_user_content_shape() -> None:
    audit = configure_safe_logging("h3-private", disable_standard_logging=False)
    event = audit.emit("job-created", queue_depth=0)
    assert "job-created" in repr(event)

    with pytest.raises(TypeError):
        audit.emit("job-created", prompt="secret")  # type: ignore[call-arg]
    with pytest.raises(UnsafeAuditValue):
        audit.emit("../../unsafe")


def test_invalid_rotation_preserves_last_valid_credential_snapshot() -> None:
    store = _store()
    generation = store.snapshot().generation

    with pytest.raises(CredentialError):
        store.replace([])

    assert store.snapshot().generation == generation
    assert store.authenticate(TOKEN).owner_id == "owner"


def test_application_factory_fails_closed_without_credentials() -> None:
    with pytest.raises(RuntimeError, match="credentials are not configured"):
        create_app(settings=RuntimeSettings(environment=Environment.TEST))


def test_invalid_event_buffer_configuration_fails_before_first_request() -> None:
    with pytest.raises(ValueError):
        RuntimeSettings(
            environment=Environment.TEST,
            max_event_buffer_bytes=64 * 1024 - 1,
        )


def test_result_storage_directory_is_redacted_from_settings_repr(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "private-results"
    settings = RuntimeSettings(
        environment=Environment.TEST,
        result_storage_mode=ResultStorageMode.PERSISTENT,
        result_storage_directory=directory,
    )

    assert str(directory) not in repr(settings)


def test_secure_credential_file_can_be_atomically_reloaded(tmp_path: Path) -> None:
    old_secret = base64.urlsafe_b64encode(b"o" * 32).decode().rstrip("=")
    new_secret = base64.urlsafe_b64encode(b"n" * 32).decode().rstrip("=")
    credential_file = tmp_path / "credentials.json"

    def write(kid: str, secret: str) -> None:
        credential_file.write_text(
            json.dumps(
                {
                    "version": 1,
                    "tokens": [
                        {
                            "kid": kid,
                            "owner_id": "owner",
                            "secret": secret,
                            "enabled": True,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        credential_file.chmod(0o600)

    write("old", old_secret)
    app = create_app(
        settings=RuntimeSettings(
            environment=Environment.TEST,
            credentials_file=credential_file,
        )
    )
    assert app.state.credential_store.authenticate(f"h3p.old.{old_secret}").owner_id == (
        "owner"
    )

    write("new", new_secret)
    assert app.state.reload_credentials()
    with pytest.raises(APIError):
        app.state.credential_store.authenticate(f"h3p.old.{old_secret}")
    assert app.state.credential_store.authenticate(f"h3p.new.{new_secret}").owner_id == (
        "owner"
    )
