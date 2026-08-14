"""One-time loopback delivery of in-memory input assets to a ComfyUI Worker.

The public upload API stores bytes in the Gateway process.  Immediately before
an I2V graph is queued, ownership of the verified bytearray moves here and a
single-use capability is embedded in the fixed workflow.  The Worker can fetch
the bytes once from a literal IPv4 loopback listener; no filename, job id, URL,
or caller-selected destination crosses the boundary.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import re
import secrets
import socket
import time
from dataclasses import dataclass, field
from typing import Final, Self
from uuid import UUID

from app.core.memory_store import wipe_bytearray


ASSET_HOST: Final[str] = "127.0.0.1"
ASSET_PORT: Final[int] = 9189
ASSET_PATH: Final[str] = "/v1/asset"
AUTHORIZATION_SCHEME: Final[str] = "PrivateAsset"
MAX_ASSET_BYTES: Final[int] = 32 * 1024 * 1024
MAX_HEADER_BYTES: Final[int] = 16 * 1024
MAX_HEADER_COUNT: Final[int] = 64
# A cold HDD-backed Worker can spend several minutes loading the pinned H3
# models before ComfyUI evaluates the independent asset node.  Five minutes is
# still bounded and the executor revokes the capability immediately on every
# terminal/cancel path.
DEFAULT_TOKEN_TTL_SECONDS: Final[float] = 300.0
_TOKEN_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^h3at1\.([A-Za-z0-9_-]{43})$"
)
_WORKER_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"
)


class AssetBrokerError(RuntimeError):
    """Stable, content-free asset broker failure."""


def _validate_token(value: object) -> str:
    if not isinstance(value, str) or len(value) > 96:
        raise AssetBrokerError("asset token is invalid")
    match = _TOKEN_PATTERN.fullmatch(value)
    if match is None:
        raise AssetBrokerError("asset token is invalid")
    try:
        decoded = base64.b64decode(
            (match.group(1) + "=").encode("ascii"),
            altchars=b"-_",
            validate=True,
        )
    except (UnicodeError, binascii.Error, ValueError):
        raise AssetBrokerError("asset token is invalid") from None
    if len(decoded) != 32:
        raise AssetBrokerError("asset token is invalid")
    return value


@dataclass(frozen=True, slots=True)
class PrivateAssetToken:
    """Opaque process-memory capability for exactly one asset read."""

    _value: str = field(repr=False)

    def __post_init__(self) -> None:
        _validate_token(self._value)

    @classmethod
    def issue(cls) -> Self:
        encoded = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")
        return cls(f"h3at1.{encoded.rstrip('=')}")

    @classmethod
    def from_secret(cls, value: str) -> Self:
        return cls(value)

    def get_secret_value(self) -> str:
        return self._value


@dataclass(slots=True)
class _AssetSession:
    job_id: str = field(repr=False)
    run_epoch: int
    worker_id: str
    asset_role: str
    expires_at: float
    buffer: bytearray | None = field(repr=False)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)


class LoopbackAssetBroker:
    """Serve single-use in-memory assets on a fixed loopback-only surface."""

    def __init__(
        self,
        *,
        port: int = ASSET_PORT,
        token_ttl_seconds: float = DEFAULT_TOKEN_TTL_SECONDS,
        clock: callable = time.monotonic,
    ) -> None:
        if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
            raise ValueError("asset broker port is invalid")
        if (
            isinstance(token_ttl_seconds, bool)
            or not isinstance(token_ttl_seconds, (int, float))
            or not 1 <= float(token_ttl_seconds) <= 300
        ):
            raise ValueError("asset token TTL is invalid")
        self._port = port
        self._ttl = float(token_ttl_seconds)
        self._clock = clock
        self._sessions: dict[bytes, _AssetSession] = {}
        self._retired: set[bytes] = set()
        self._sessions_lock = asyncio.Lock()
        self._lifecycle_lock = asyncio.Lock()
        self._server: asyncio.AbstractServer | None = None
        self._tasks: set[asyncio.Task[object]] = set()
        self._writers: set[asyncio.StreamWriter] = set()
        self._stopping = False

    @property
    def is_started(self) -> bool:
        return self._server is not None

    @property
    def port(self) -> int:
        server = self._server
        if server is not None and server.sockets:
            return int(server.sockets[0].getsockname()[1])
        return self._port

    async def start(self) -> None:
        async with self._lifecycle_lock:
            if self._server is not None:
                return
            server = await asyncio.start_server(
                self._handle_connection,
                host=ASSET_HOST,
                port=self._port,
                family=socket.AF_INET,
                limit=MAX_HEADER_BYTES + 1,
                reuse_address=True,
                reuse_port=False,
                start_serving=True,
            )
            addresses = {sock.getsockname()[0] for sock in (server.sockets or ())}
            if addresses != {ASSET_HOST}:
                server.close()
                await server.wait_closed()
                raise AssetBrokerError("asset listener boundary rejected")
            self._server = server

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            server = self._server
            self._server = None
            self._stopping = True
            try:
                if server is not None:
                    server.close()
                    await server.wait_closed()
                for writer in tuple(self._writers):
                    writer.close()
                tasks = tuple(task for task in self._tasks if task is not asyncio.current_task())
                for task in tasks:
                    task.cancel()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
                async with self._sessions_lock:
                    sessions = tuple(self._sessions.values())
                    self._sessions.clear()
                    self._retired.clear()
                for session in sessions:
                    async with session.lock:
                        wipe_bytearray(session.buffer)
                        session.buffer = None
            finally:
                self._stopping = False

    async def register(
        self,
        token: PrivateAssetToken,
        buffer: bytearray,
        *,
        job_id: str,
        run_epoch: int,
        worker_id: str,
        asset_role: str,
    ) -> None:
        """Take ownership of one verified buffer without copying it."""

        if not isinstance(token, PrivateAssetToken):
            raise TypeError("token must be PrivateAssetToken")
        self._validate_identity(job_id, run_epoch, worker_id)
        if asset_role != "input_image":
            raise ValueError("asset role is invalid")
        if type(buffer) is not bytearray or not 1 <= len(buffer) <= MAX_ASSET_BYTES:
            raise ValueError("asset buffer is invalid")
        key = self._token_key(token)
        session = _AssetSession(
            job_id=job_id,
            run_epoch=run_epoch,
            worker_id=worker_id,
            asset_role=asset_role,
            expires_at=float(self._clock()) + self._ttl,
            buffer=buffer,
        )
        async with self._sessions_lock:
            if self._stopping:
                raise AssetBrokerError("asset broker is stopping")
            if key in self._sessions or key in self._retired:
                raise AssetBrokerError("asset token was already used")
            self._sessions[key] = session

    async def unregister(self, token: PrivateAssetToken) -> None:
        """Idempotently revoke an unread token and erase its buffer."""

        key = self._token_key(token)
        async with self._sessions_lock:
            session = self._sessions.pop(key, None)
            self._retired.add(key)
        if session is not None:
            async with session.lock:
                wipe_bytearray(session.buffer)
                session.buffer = None

    async def _handle_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        self._writers.add(writer)
        body: bytearray | None = None
        try:
            async with asyncio.timeout(15.0):
                token = await self._read_request(reader)
                body = await self._consume(token)
                digest = hashlib.sha256(body).hexdigest()
                header = (
                    "HTTP/1.1 200 OK\r\n"
                    "Content-Type: application/octet-stream\r\n"
                    f"Content-Length: {len(body)}\r\n"
                    f"X-Content-SHA256: {digest}\r\n"
                    "Cache-Control: no-store\r\n"
                    "X-Content-Type-Options: nosniff\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("ascii")
                writer.write(header)
                writer.write(body)
                await writer.drain()
        except asyncio.CancelledError:
            raise
        except PermissionError:
            await self._write_error(writer, 401, "Unauthorized")
        except (ValueError, asyncio.IncompleteReadError):
            await self._write_error(writer, 400, "Bad Request")
        except TimeoutError:
            await self._write_error(writer, 408, "Request Timeout")
        except Exception:
            await self._write_error(writer, 500, "Internal Server Error")
        finally:
            wipe_bytearray(body)
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass
            self._writers.discard(writer)
            if task is not None:
                self._tasks.discard(task)

    async def _read_request(self, reader: asyncio.StreamReader) -> PrivateAssetToken:
        request_line = await reader.readline()
        if request_line != f"GET {ASSET_PATH} HTTP/1.1\r\n".encode("ascii"):
            raise ValueError("invalid asset request")
        total = len(request_line)
        headers: dict[str, str] = {}
        for _ in range(MAX_HEADER_COUNT):
            line = await reader.readline()
            total += len(line)
            if total > MAX_HEADER_BYTES:
                raise ValueError("asset headers are too large")
            if line == b"\r\n":
                break
            if not line.endswith(b"\r\n") or b":" not in line:
                raise ValueError("invalid asset header")
            name, value = line[:-2].split(b":", 1)
            try:
                key = name.decode("ascii").lower()
                decoded = value.decode("ascii").strip()
            except UnicodeError:
                raise ValueError("invalid asset header") from None
            if key in headers:
                raise ValueError("duplicate asset header")
            headers[key] = decoded
        else:
            raise ValueError("too many asset headers")
        if headers.get("host") not in {ASSET_HOST, f"{ASSET_HOST}:{self.port}"}:
            raise ValueError("invalid asset host")
        if headers.get("content-length") not in {None, "0"}:
            raise ValueError("asset GET cannot carry a body")
        if "transfer-encoding" in headers:
            raise ValueError("asset GET cannot be chunked")
        prefix = f"{AUTHORIZATION_SCHEME} "
        authorization = headers.get("authorization", "")
        if not authorization.startswith(prefix):
            raise PermissionError
        try:
            return PrivateAssetToken.from_secret(authorization[len(prefix) :])
        except AssetBrokerError:
            raise PermissionError from None

    async def _consume(self, token: PrivateAssetToken) -> bytearray:
        key = self._token_key(token)
        async with self._sessions_lock:
            session = self._sessions.pop(key, None)
            self._retired.add(key)
        if session is None:
            raise PermissionError
        async with session.lock:
            buffer = session.buffer
            session.buffer = None
            if buffer is None or float(self._clock()) >= session.expires_at:
                wipe_bytearray(buffer)
                raise PermissionError
            return buffer

    @staticmethod
    async def _write_error(
        writer: asyncio.StreamWriter,
        status: int,
        reason: str,
    ) -> None:
        try:
            writer.write(
                (
                    f"HTTP/1.1 {status} {reason}\r\n"
                    "Content-Length: 0\r\n"
                    "Cache-Control: no-store\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("ascii")
            )
            await writer.drain()
        except (ConnectionError, OSError):
            pass

    @staticmethod
    def _token_key(token: PrivateAssetToken) -> bytes:
        if not isinstance(token, PrivateAssetToken):
            raise TypeError("token must be PrivateAssetToken")
        return hashlib.sha256(token.get_secret_value().encode("ascii")).digest()

    @staticmethod
    def _validate_identity(job_id: str, run_epoch: int, worker_id: str) -> None:
        try:
            parsed = UUID(job_id)
        except (ValueError, TypeError, AttributeError):
            raise ValueError("asset run identity is invalid") from None
        if str(parsed) != job_id or type(run_epoch) is not int or run_epoch <= 0:
            raise ValueError("asset run identity is invalid")
        if not isinstance(worker_id, str) or _WORKER_PATTERN.fullmatch(worker_id) is None:
            raise ValueError("asset run identity is invalid")


__all__ = [
    "ASSET_HOST",
    "ASSET_PATH",
    "ASSET_PORT",
    "AUTHORIZATION_SCHEME",
    "AssetBrokerError",
    "LoopbackAssetBroker",
    "MAX_ASSET_BYTES",
    "PrivateAssetToken",
]
