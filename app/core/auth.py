"""In-memory bearer authentication with owner-scoped token rotation."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import os
import re
import secrets
import stat
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Final, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    SecretStr,
    StrictBool,
    StrictStr,
    field_validator,
)
from starlette.requests import Request

from app.core.errors import APIError, ErrorCode


TOKEN_PREFIX: Final[str] = "h3p"
MIN_TOKEN_SECRET_BYTES: Final[int] = 32
MAX_TOKEN_SECRET_BYTES: Final[int] = 128
MAX_CREDENTIAL_FILE_BYTES: Final[int] = 1024 * 1024

_IDENTIFIER_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_SECRET_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_-]{43,172}={0,2}$")
_QUERY_TOKEN_KEYS: Final[frozenset[str]] = frozenset(
    {"access_token", "api_key", "authorization", "token"}
)
_DUMMY_DIGEST: Final[bytes] = hashlib.sha256(b"invalid-token-placeholder").digest()


class CredentialError(RuntimeError):
    """Content-safe credential loading or validation failure."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _normalize_datetime(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        raise CredentialError("credential timestamps must include a timezone")
    return value.astimezone(timezone.utc)


def _decode_secret(secret: str) -> bytes:
    if _SECRET_PATTERN.fullmatch(secret) is None:
        raise CredentialError("credential secret format is invalid")
    try:
        padding = "=" * ((4 - len(secret) % 4) % 4)
        decoded = base64.b64decode(
            (secret + padding).encode("ascii"),
            altchars=b"-_",
            validate=True,
        )
    except (UnicodeEncodeError, binascii.Error, ValueError):
        raise CredentialError("credential secret format is invalid") from None
    if not MIN_TOKEN_SECRET_BYTES <= len(decoded) <= MAX_TOKEN_SECRET_BYTES:
        raise CredentialError("credential secret entropy is insufficient")
    return decoded


def _validate_identifier(value: str) -> str:
    if _IDENTIFIER_PATTERN.fullmatch(value) is None:
        raise CredentialError("credential identifier is invalid")
    return value


def _compose_token(kid: str, secret: str) -> str:
    _validate_identifier(kid)
    _decode_secret(secret)
    return f"{TOKEN_PREFIX}.{kid}.{secret.rstrip('=')}"


def _parse_token(token: str) -> tuple[str, str]:
    if len(token) > 256 or token.count(".") != 2:
        raise CredentialError("bearer credential is invalid")
    prefix, kid, secret = token.split(".", 2)
    if prefix != TOKEN_PREFIX:
        raise CredentialError("bearer credential is invalid")
    _validate_identifier(kid)
    _decode_secret(secret)
    return kid, secret


@dataclass(frozen=True, slots=True)
class TokenRecord:
    """One credential record; only a digest of the bearer token is retained."""

    kid: str
    owner_id: str
    digest: bytes = field(repr=False)
    not_before: datetime | None = None
    expires_at: datetime | None = None
    enabled: bool = True

    def __post_init__(self) -> None:
        _validate_identifier(self.kid)
        _validate_identifier(self.owner_id)
        if len(self.digest) != hashlib.sha256().digest_size:
            raise CredentialError("credential digest is invalid")
        normalized_not_before = _normalize_datetime(self.not_before)
        normalized_expires_at = _normalize_datetime(self.expires_at)
        if (
            normalized_not_before is not None
            and normalized_expires_at is not None
            and normalized_expires_at <= normalized_not_before
        ):
            raise CredentialError("credential validity interval is invalid")
        object.__setattr__(self, "not_before", normalized_not_before)
        object.__setattr__(self, "expires_at", normalized_expires_at)

    @classmethod
    def from_secret(
        cls,
        *,
        kid: str,
        owner_id: str,
        secret: str,
        not_before: datetime | None = None,
        expires_at: datetime | None = None,
        enabled: bool = True,
    ) -> Self:
        token = _compose_token(kid, secret)
        return cls(
            kid=kid,
            owner_id=owner_id,
            digest=hashlib.sha256(token.encode("ascii")).digest(),
            not_before=not_before,
            expires_at=expires_at,
            enabled=enabled,
        )

    def is_active(self, now: datetime) -> bool:
        if not self.enabled:
            return False
        if self.not_before is not None and now < self.not_before:
            return False
        return self.expires_at is None or now < self.expires_at


@dataclass(frozen=True, slots=True)
class IssuedCredential:
    token: SecretStr
    record: TokenRecord


def issue_credential(
    *,
    kid: str,
    owner_id: str,
    not_before: datetime | None = None,
    expires_at: datetime | None = None,
) -> IssuedCredential:
    """Generate a 256-bit credential for provisioning or tests.

    The caller is responsible for displaying or placing the returned secret in
    an approved credential channel exactly once; this module never persists it.
    """

    secret = base64.urlsafe_b64encode(secrets.token_bytes(MIN_TOKEN_SECRET_BYTES)).decode(
        "ascii"
    ).rstrip("=")
    token = _compose_token(kid, secret)
    return IssuedCredential(
        token=SecretStr(token),
        record=TokenRecord.from_secret(
            kid=kid,
            owner_id=owner_id,
            secret=secret,
            not_before=not_before,
            expires_at=expires_at,
        ),
    )


class _CredentialEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    kid: StrictStr
    owner_id: StrictStr
    secret: SecretStr
    not_before: datetime | None = None
    expires_at: datetime | None = None
    enabled: StrictBool = True

    @field_validator("kid", "owner_id")
    @classmethod
    def validate_identifier(cls, value: str) -> str:
        try:
            return _validate_identifier(value)
        except CredentialError:
            raise ValueError("credential identifier is invalid") from None


class _CredentialDocument(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    version: Literal[1] = 1
    tokens: list[_CredentialEntry]


class CredentialLoader:
    """Read credential records from one small, protected regular file."""

    __slots__ = ("_path", "_require_secure_permissions")

    def __init__(self, path: Path, *, require_secure_permissions: bool = True) -> None:
        self._path = Path(path)
        self._require_secure_permissions = require_secure_permissions

    @property
    def path(self) -> Path:
        return self._path

    def source_is_secure(self) -> bool:
        try:
            file_stat = self._path.stat(follow_symlinks=False)
        except (OSError, ValueError):
            return False
        if not stat.S_ISREG(file_stat.st_mode):
            return False
        if self._require_secure_permissions and file_stat.st_mode & 0o077:
            return False
        if file_stat.st_uid not in {0, os.geteuid()}:
            return False
        return 0 < file_stat.st_size <= MAX_CREDENTIAL_FILE_BYTES

    def _read_bytes(self) -> bytes:
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(self._path, flags)
        except OSError:
            raise CredentialError("credential source is unavailable") from None
        try:
            file_stat = os.fstat(descriptor)
            if not stat.S_ISREG(file_stat.st_mode):
                raise CredentialError("credential source is not a regular file")
            if self._require_secure_permissions and file_stat.st_mode & 0o077:
                raise CredentialError("credential source permissions are insecure")
            if file_stat.st_uid not in {0, os.geteuid()}:
                raise CredentialError("credential source owner is invalid")
            if not 0 < file_stat.st_size <= MAX_CREDENTIAL_FILE_BYTES:
                raise CredentialError("credential source size is invalid")
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = os.read(descriptor, min(65_536, MAX_CREDENTIAL_FILE_BYTES + 1 - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if total > MAX_CREDENTIAL_FILE_BYTES:
                    raise CredentialError("credential source size is invalid")
            return b"".join(chunks)
        except OSError:
            raise CredentialError("credential source could not be read") from None
        finally:
            os.close(descriptor)

    def load_records(self) -> tuple[TokenRecord, ...]:
        raw = self._read_bytes()
        try:
            # Strict Pydantic models still accept RFC 3339 timestamps when
            # validating their native JSON representation.  Parsing to Python
            # first would incorrectly reject every timestamp string.
            document = _CredentialDocument.model_validate_json(raw)
            records = tuple(
                TokenRecord.from_secret(
                    kid=entry.kid,
                    owner_id=entry.owner_id,
                    secret=entry.secret.get_secret_value(),
                    not_before=entry.not_before,
                    expires_at=entry.expires_at,
                    enabled=entry.enabled,
                )
                for entry in document.tokens
            )
        except (CredentialError, UnicodeError, ValueError, TypeError):
            raise CredentialError("credential document is invalid") from None
        return records


@dataclass(frozen=True, slots=True)
class CredentialSnapshot:
    generation: int
    records: Mapping[str, TokenRecord]


@dataclass(frozen=True, slots=True)
class AuthContext:
    """Authenticated identity.  Jobs are owned by ``owner_id``, not ``kid``."""

    owner_id: str
    kid: str
    credential_generation: int
    _token_digest: bytes = field(repr=False)


def _build_snapshot(
    records: Iterable[TokenRecord],
    *,
    generation: int,
    now: datetime,
) -> CredentialSnapshot:
    indexed: dict[str, TokenRecord] = {}
    for record in records:
        if record.kid in indexed:
            raise CredentialError("duplicate credential identifier")
        indexed[record.kid] = record
    if not indexed or not any(record.is_active(now) for record in indexed.values()):
        raise CredentialError("no active credentials are configured")
    return CredentialSnapshot(generation, MappingProxyType(indexed))


class CredentialStore:
    """Atomically replaceable in-memory token index."""

    __slots__ = ("_clock", "_loader", "_lock", "_snapshot")

    def __init__(
        self,
        records: Iterable[TokenRecord],
        *,
        loader: CredentialLoader | None = None,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._clock = clock
        self._loader = loader
        self._lock = threading.RLock()
        now = _normalize_datetime(clock())
        assert now is not None
        self._snapshot = _build_snapshot(records, generation=1, now=now)

    @classmethod
    def from_loader(cls, loader: CredentialLoader) -> Self:
        return cls(loader.load_records(), loader=loader)

    def snapshot(self) -> CredentialSnapshot:
        return self._snapshot

    def replace(self, records: Iterable[TokenRecord]) -> CredentialSnapshot:
        """Validate a complete replacement before publishing it atomically."""

        with self._lock:
            current = self._snapshot
            now = _normalize_datetime(self._clock())
            assert now is not None
            replacement = _build_snapshot(
                records,
                generation=current.generation + 1,
                now=now,
            )
            self._snapshot = replacement
            return replacement

    def reload(self) -> CredentialSnapshot:
        """Reload from the configured source; failure leaves the old set live."""

        if self._loader is None:
            raise CredentialError("credential reload source is not configured")
        records = self._loader.load_records()
        return self.replace(records)

    def active_token_count(self, *, at: datetime | None = None) -> int:
        now = _normalize_datetime(at or self._clock())
        assert now is not None
        return sum(record.is_active(now) for record in self._snapshot.records.values())

    def authenticate(self, token: str) -> AuthContext:
        try:
            kid, _ = _parse_token(token)
        except CredentialError:
            hmac.compare_digest(_DUMMY_DIGEST, hashlib.sha256(b"invalid").digest())
            raise APIError(ErrorCode.AUTH_REQUIRED) from None

        candidate_digest = hashlib.sha256(token.encode("ascii")).digest()
        snapshot = self._snapshot
        record = snapshot.records.get(kid)
        expected_digest = _DUMMY_DIGEST if record is None else record.digest
        digest_matches = hmac.compare_digest(candidate_digest, expected_digest)
        now = _normalize_datetime(self._clock())
        assert now is not None
        if record is None or not digest_matches or not record.is_active(now):
            raise APIError(ErrorCode.AUTH_REQUIRED)
        return AuthContext(
            owner_id=record.owner_id,
            kid=record.kid,
            credential_generation=snapshot.generation,
            _token_digest=candidate_digest,
        )

    def is_active(self, context: AuthContext) -> bool:
        snapshot = self._snapshot
        record = snapshot.records.get(context.kid)
        now = _normalize_datetime(self._clock())
        assert now is not None
        return bool(
            record is not None
            and hmac.compare_digest(record.owner_id, context.owner_id)
            and hmac.compare_digest(record.digest, context._token_digest)
            and record.is_active(now)
        )


def require_owner(resource_owner_id: str, context: AuthContext) -> None:
    """Enforce object ownership without revealing whether the object exists."""

    if not hmac.compare_digest(resource_owner_id, context.owner_id):
        raise APIError(ErrorCode.JOB_NOT_FOUND)


class BearerTokenAuthenticator:
    """FastAPI dependency with strict, header-only bearer parsing."""

    __slots__ = ("_store",)

    def __init__(self, store: CredentialStore) -> None:
        self._store = store

    async def __call__(self, request: Request) -> AuthContext:
        if any(key.lower() in _QUERY_TOKEN_KEYS for key in request.query_params.keys()):
            raise APIError(ErrorCode.AUTH_REQUIRED)
        authorization_values = request.headers.getlist("authorization")
        if len(authorization_values) != 1:
            raise APIError(ErrorCode.AUTH_REQUIRED)
        parts = authorization_values[0].split()
        if len(parts) != 2 or parts[0].lower() != "bearer":
            raise APIError(ErrorCode.AUTH_REQUIRED)
        return self._store.authenticate(parts[1])


__all__ = [
    "AuthContext",
    "BearerTokenAuthenticator",
    "CredentialError",
    "CredentialLoader",
    "CredentialSnapshot",
    "CredentialStore",
    "IssuedCredential",
    "MIN_TOKEN_SECRET_BYTES",
    "TOKEN_PREFIX",
    "TokenRecord",
    "issue_credential",
    "require_owner",
]
