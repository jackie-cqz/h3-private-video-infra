"""Composable fail-closed startup checks with content-safe results."""

from __future__ import annotations

import logging
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Final, Protocol

from app.core.auth import CredentialLoader, CredentialStore
from app.core.config import RuntimeSettings


class StartupCheck(Protocol):
    check_id: str

    def check(self) -> "StartupCheckResult": ...


@dataclass(frozen=True, slots=True)
class StartupCheckResult:
    """A result intentionally containing no paths, identities, or raw values."""

    check_id: str
    passed: bool
    error_code: str | None = None

    def __post_init__(self) -> None:
        if not self.check_id or len(self.check_id) > 64:
            raise ValueError("invalid startup check identifier")
        if self.passed == (self.error_code is not None):
            raise ValueError("startup check result is inconsistent")


class StartupCheckError(RuntimeError):
    """Required startup checks failed; details remain stable and content-free."""

    __slots__ = ("results",)

    def __init__(self, results: tuple[StartupCheckResult, ...]) -> None:
        self.results = results
        failed_count = sum(not result.passed for result in results)
        super().__init__(f"required startup checks failed ({failed_count})")


class StartupCheckRunner:
    __slots__ = ("_checks",)

    def __init__(self, checks: Iterable[StartupCheck]) -> None:
        self._checks = tuple(checks)
        check_ids = [check.check_id for check in self._checks]
        if not check_ids or len(check_ids) != len(set(check_ids)):
            raise ValueError("startup checks must be non-empty and uniquely named")

    def run(self) -> tuple[StartupCheckResult, ...]:
        results: list[StartupCheckResult] = []
        for check in self._checks:
            try:
                result = check.check()
                if result.check_id != check.check_id:
                    raise ValueError("startup check returned the wrong identifier")
            except Exception:
                # Startup exceptions can carry paths, configuration, or secret
                # material.  Convert them without preserving or logging detail.
                result = StartupCheckResult(
                    check_id=check.check_id,
                    passed=False,
                    error_code="STARTUP_CHECK_ERROR",
                )
            results.append(result)
        immutable_results = tuple(results)
        if any(not result.passed for result in immutable_results):
            raise StartupCheckError(immutable_results)
        return immutable_results


class AuthConfiguredCheck:
    check_id: Final[str] = "auth-configured"

    __slots__ = ("_store",)

    def __init__(self, store: CredentialStore) -> None:
        self._store = store

    def check(self) -> StartupCheckResult:
        passed = self._store.active_token_count() > 0
        return StartupCheckResult(
            self.check_id,
            passed,
            None if passed else "AUTH_NOT_CONFIGURED",
        )


class SingleProcessCheck:
    check_id: Final[str] = "single-process"

    __slots__ = ("_environ", "_settings")

    def __init__(
        self,
        settings: RuntimeSettings,
        *,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self._settings = settings
        self._environ = os.environ if environ is None else environ

    def check(self) -> StartupCheckResult:
        passed = self._settings.worker_processes == 1
        for key in ("WEB_CONCURRENCY", "UVICORN_WORKERS"):
            configured = self._environ.get(key)
            if configured is not None and configured.strip() != "1":
                passed = False
        # Avoid trying to parse arbitrary Gunicorn command strings.  A
        # multi-process Gunicorn wrapper is outside the supported deployment.
        if self._environ.get("GUNICORN_CMD_ARGS"):
            passed = False
        return StartupCheckResult(
            self.check_id,
            passed,
            None if passed else "MULTI_PROCESS_GATEWAY",
        )


class ProductionLoggingCheck:
    check_id: Final[str] = "production-logging"

    __slots__ = ("_settings",)

    def __init__(self, settings: RuntimeSettings) -> None:
        self._settings = settings

    def check(self) -> StartupCheckResult:
        passed = not self._settings.debug and not self._settings.access_log
        if self._settings.is_production:
            # Persistent file handlers are never allowed.  Stream handlers are
            # not accepted as the content-safe application logger, but Uvicorn
            # may install them before this check; config/access-log checks and
            # configure_safe_logging provide the two relevant controls.
            loggers = [logging.getLogger()]
            loggers.extend(
                logging.getLogger(name) for name in tuple(logging.root.manager.loggerDict)
            )
            if any(
                isinstance(handler, logging.FileHandler)
                for logger in loggers
                for handler in logger.handlers
            ):
                passed = False
        return StartupCheckResult(
            self.check_id,
            passed,
            None if passed else "UNSAFE_LOGGING_CONFIGURATION",
        )


class CredentialSourceCheck:
    check_id: Final[str] = "credential-source"

    __slots__ = ("_loader", "_required")

    def __init__(
        self,
        loader: CredentialLoader | None,
        *,
        required: bool,
    ) -> None:
        self._loader = loader
        self._required = required

    def check(self) -> StartupCheckResult:
        if self._loader is None:
            passed = not self._required
        else:
            passed = self._loader.source_is_secure()
        return StartupCheckResult(
            self.check_id,
            passed,
            None if passed else "CREDENTIAL_SOURCE_INSECURE",
        )


def build_m1_startup_checks(
    settings: RuntimeSettings,
    store: CredentialStore,
    *,
    loader: CredentialLoader | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[StartupCheck, ...]:
    """Build M1 checks; M5 extends this tuple with host/Worker checks."""

    return (
        AuthConfiguredCheck(store),
        SingleProcessCheck(settings, environ=environ),
        ProductionLoggingCheck(settings),
        CredentialSourceCheck(loader, required=settings.is_production),
    )


__all__ = [
    "AuthConfiguredCheck",
    "CredentialSourceCheck",
    "ProductionLoggingCheck",
    "SingleProcessCheck",
    "StartupCheck",
    "StartupCheckError",
    "StartupCheckResult",
    "StartupCheckRunner",
    "build_m1_startup_checks",
]
