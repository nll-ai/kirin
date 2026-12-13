"""ObstoreBackend: the sole module in Kirin that imports obstore.

@spec STOR-OPS-002, STOR-OPS-004, STOR-OPS-006, STOR-OPS-010, STOR-OPS-011,
      STOR-OPS-012, STOR-OPS-013, STOR-OPS-014, STOR-OPS-015, STOR-OPS-016,
      STOR-OPS-017, STOR-OPS-018, STOR-OPS-019, STOR-OPS-020, STOR-OPS-021,
      STOR-OPS-022, STOR-OPS-023, STOR-OPS-030, STOR-OPS-031, STOR-OPS-032,
      STOR-OPS-033, STOR-OPS-034, STOR-OPS-035, STOR-OPS-036, STOR-OPS-037,
      STOR-OPS-038, STOR-OPS-039, STOR-OPS-040, STOR-OPS-041, STOR-OPS-042,
      STOR-OPS-050, STOR-OPS-051, STOR-OPS-052, STOR-OPS-053, STOR-OPS-054,
      STOR-OPS-055, STOR-OPS-056, STOR-OPS-057, STOR-OPS-058, STOR-CAS-001,
      STOR-CAS-002, STOR-CAS-003, STOR-CAS-004, STOR-CAS-005, STOR-CAS-010,
      STOR-CAS-011, STOR-CAS-012, STOR-CAS-013, STOR-CAS-020, STOR-CAS-021,
      STOR-CAS-022, STOR-CAS-023, STOR-CAS-024, STOR-CAS-025, STOR-CAS-026,
      STOR-CAS-027, STOR-CAS-028, STOR-CAS-029, STOR-CAS-030
"""

from __future__ import annotations

import errno
import hashlib
import io
import os
import re
import stat
import sys
import threading
import time
import uuid
import weakref
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from datetime import timezone
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import unquote, urlsplit
from urllib.request import url2pathname

import obstore
from loguru import logger
from obstore import exceptions as obs_exc
from obstore.store import (
    AzureStore,
    GCSStore,
    HTTPStore,
    LocalStore,
    MemoryStore,
    S3Store,
    from_url,
)

from kirin.exceptions import (
    CorruptManifestError,
    InvalidPathError,
    ObjectAlreadyExistsError,
    ObjectNotFoundError,
    PayloadTooLargeError,
    PreconditionFailedError,
    StorageAuthError,
    StorageConfigError,
    StorageError,
    StorageNotSupportedError,
)
from kirin.storage.backend import StorageBackend
from kirin.storage.layout import (
    is_internal_hidden_path,
    is_mutable_head_key,
    matches_segment_prefix,
    validate_storage_key,
    validate_storage_prefix,
)
from kirin.storage.manifests import HEAD_MAX_BYTES
from kirin.storage.sanitize import sanitize_uri, scrub_error_text
from kirin.storage.types import (
    DEFAULT_BUFFER_SIZE,
    DEFAULT_CHUNK_SIZE,
    MAX_CHUNK_SIZE,
    GetResponse,
    ListDelimiterResult,
    ObjectInfo,
    ObjectVersion,
)

if sys.platform != "win32":
    import fcntl
else:
    import msvcrt

SCHEME_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*)://")
CLOUD_SCHEMES: frozenset[str] = frozenset(
    {"s3", "s3a", "gs", "az", "azure", "abfs", "abfss"}
)
LOCAL_LOCK_TIMEOUT_SECONDS: float = 30.0
DELETE_BATCH_SIZE: int = 1000
DEFAULT_CONNECT_TIMEOUT: str = "10s"
DEFAULT_REQUEST_TIMEOUT: str = "60s"

MEMORY_STORE_URIS: dict[int, tuple[weakref.ref[MemoryStore], str]] = {}
MEMORY_URI_LOCK = threading.Lock()


def remove_memory_store_uri(store_id: int, ref: weakref.ref[MemoryStore]) -> None:
    """Remove finalized MemoryStore entry without disturbing a reused address."""
    with MEMORY_URI_LOCK:
        entry = MEMORY_STORE_URIS.get(store_id)
        if entry is not None and entry[0] is ref:
            del MEMORY_STORE_URIS[store_id]


THREAD_LOCKS_GUARD = threading.Lock()
THREAD_LOCKS: dict[tuple[Path, str], threading.Lock] = {}


def reset_local_lock_registry_after_fork() -> None:
    """Re-initialize in-process lock registry in child processes after fork()."""
    global THREAD_LOCKS_GUARD, THREAD_LOCKS
    THREAD_LOCKS_GUARD = threading.Lock()
    THREAD_LOCKS = {}


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=reset_local_lock_registry_after_fork)


def get_thread_lock(resolved_root: Path, lock_token: str) -> threading.Lock:
    """Return a per-(resolved_root, lock_token) threading.Lock."""
    key = (resolved_root, lock_token)
    with THREAD_LOCKS_GUARD:
        lock = THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            THREAD_LOCKS[key] = lock
        return lock


def get_memory_store_uri(store: MemoryStore) -> str:
    """Return a stable, process-lifetime-unique memory://id-<uuid4_hex> URI."""
    store_id = id(store)
    with MEMORY_URI_LOCK:
        entry = MEMORY_STORE_URIS.get(store_id)
        if entry is not None and entry[0]() is store:
            return entry[1]
        uri = f"memory://id-{uuid.uuid4().hex}"
        ref = weakref.ref(store)
        MEMORY_STORE_URIS[store_id] = (ref, uri)
        weakref.finalize(store, remove_memory_store_uri, store_id, ref)
        return uri


def from_obstore_meta(
    raw: Any,
    *,
    version_override: str | None = None,
) -> ObjectInfo:
    """Convert obstore ObjectMeta TypedDict to frozen Kirin ObjectInfo."""
    ts = raw["last_modified"]
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    else:
        ts = ts.astimezone(timezone.utc)
    ver = (
        version_override if version_override is not None else raw.get("version")
    ) or None
    return ObjectInfo(
        path=raw["path"],
        size=raw["size"],
        last_modified=ts,
        version=ObjectVersion(e_tag=raw.get("e_tag") or None, version=ver),
    )


def from_obstore_put_result(
    raw: Any,
    *,
    version_override: str | None = None,
) -> ObjectVersion:
    """Convert obstore PutResult TypedDict to frozen Kirin ObjectVersion."""
    ver = (
        version_override if version_override is not None else raw.get("version")
    ) or None
    return ObjectVersion(e_tag=raw.get("e_tag") or None, version=ver)


def to_obstore_update_mode(expected: ObjectVersion) -> dict[str, str]:
    """Build obstore UpdateVersion dict omitting None fields."""
    mode: dict[str, str] = {}
    if expected.e_tag is not None:
        mode["e_tag"] = expected.e_tag
    if expected.version is not None:
        mode["version"] = expected.version
    if not mode:
        raise ValueError(
            "expected_version must contain at least one of e_tag or version"
        )
    return mode


def is_link_or_junction(path: Path) -> bool:
    """Return True if path is a symlink or (on Windows) an NTFS junction."""
    if os.path.islink(path):
        return True
    isjunction = getattr(os.path, "isjunction", None)
    if isjunction is not None and isjunction(path):
        return True
    return False


def check_local_symlink_containment(resolved_root: Path, rel_path: str | None) -> None:
    """Reject any symlink/junction along rel_path inside resolved_root."""
    if not resolved_root.is_dir() or is_link_or_junction(resolved_root):
        raise InvalidPathError("LocalStore root is not a real directory")
    if rel_path is None:
        return
    current = resolved_root
    for seg in rel_path.split("/"):
        current = current / seg
        if is_link_or_junction(current):
            raise InvalidPathError(
                f"Symlink or junction forbidden inside LocalStore root: {rel_path!r}"
            )
    resolved_target = current.resolve()
    if not resolved_target.is_relative_to(resolved_root):
        raise InvalidPathError(
            f"Path escapes LocalStore root via symlink: {rel_path!r}"
        )


def normalize_lock_token(key: str) -> str:
    """Compute canonical lock token (collapsing .kirin-probe/*; casefold on darwin/win32)."""
    first = key.split("/", 1)[0].rstrip(". ").casefold()
    if first == ".kirin-probe":
        return ".kirin-probe"
    if sys.platform in {"darwin", "win32"}:
        return key.casefold()
    return key


def is_s3_conflict_error(exc: Exception) -> bool:
    """Detect S3 HTTP 409 ConditionalRequestConflict surfaced in GenericError."""
    text = str(exc)
    return (
        "ConditionalRequestConflict" in text or "status: 409" in text or " 409 " in text
    )


def translate_obstore_error(
    exc: Exception,
    *,
    root_uri: str,
    key: str = "",
    op: str = "",
) -> StorageError | InvalidPathError:
    """Map obstore and OS errors to scrubbed Kirin exceptions (always raised from None)."""
    scrubbed = scrub_error_text(str(exc))
    loc = f" ({key!r})" if key else ""
    msg = f"{type(exc).__name__} on {root_uri}{loc}: {scrubbed}"

    if isinstance(exc, (FileNotFoundError, obs_exc.NotFoundError)):
        return ObjectNotFoundError(msg)
    if isinstance(exc, obs_exc.AlreadyExistsError):
        return ObjectAlreadyExistsError(msg)
    if isinstance(exc, obs_exc.PreconditionError):
        return PreconditionFailedError(msg)
    if isinstance(
        exc,
        (obs_exc.UnauthenticatedError, obs_exc.PermissionDeniedError, PermissionError),
    ):
        return StorageAuthError(msg)
    if isinstance(exc, obs_exc.UnknownConfigurationKeyError):
        return StorageConfigError(msg)
    if isinstance(exc, (obs_exc.NotSupportedError, NotImplementedError)):
        return StorageNotSupportedError(msg)
    if isinstance(exc, obs_exc.InvalidPathError):
        return InvalidPathError(msg)
    if isinstance(exc, OSError) and getattr(exc, "errno", None) == errno.ELOOP:
        return InvalidPathError(msg)
    if isinstance(exc, obs_exc.GenericError) and is_s3_conflict_error(exc):
        if op == "put_if_absent":
            return ObjectAlreadyExistsError(msg)
        if op == "put_if_match":
            return PreconditionFailedError(msg)
    return StorageError(msg)


def derive_store_uri(store: Any) -> str:
    """Derive a canonical sanitized root_uri for an injected obstore ObjectStore."""
    if isinstance(store, LocalStore):
        resolved = Path(store.prefix).resolve()
        return sanitize_uri(resolved.as_uri())
    if isinstance(store, MemoryStore):
        return get_memory_store_uri(store)
    if isinstance(store, HTTPStore):
        return sanitize_uri(store.url)
    if isinstance(store, S3Store):
        cfg = store.config
        bucket = cfg.get("bucket", "")
        prefix = (store.prefix or "").strip("/")
        raw = f"s3://{bucket}/{prefix}" if prefix else f"s3://{bucket}"
        return sanitize_uri(raw)
    if isinstance(store, GCSStore):
        cfg = store.config
        bucket = cfg.get("bucket", "")
        prefix = (store.prefix or "").strip("/")
        raw = f"gs://{bucket}/{prefix}" if prefix else f"gs://{bucket}"
        return sanitize_uri(raw)
    if isinstance(store, AzureStore):
        cfg = store.config
        account = cfg.get("account_name", "")
        container = cfg.get("container_name", "")
        prefix = (store.prefix or "").strip("/")
        base = f"az://{account}/{container}" if account else f"az://{container}"
        raw = f"{base}/{prefix}" if prefix else base
        return sanitize_uri(raw)
    raise StorageConfigError(
        f"Unsupported obstore ObjectStore type: {type(store).__name__}"
    )


def parse_strict_file_uri(uri: str) -> Path:
    """Parse file:// URI rejecting remote hosts, queries, fragments, and control chars."""
    for ch in uri:
        if ord(ch) < 32 or ord(ch) == 127:
            raise InvalidPathError("file:// URI contains forbidden control characters")
    parts = urlsplit(uri)
    if parts.netloc.lower() not in ("", "localhost"):
        raise InvalidPathError(
            f"file:// URI host must be empty or 'localhost', got {parts.netloc!r}"
        )
    if parts.query or parts.fragment:
        raise InvalidPathError("file:// URI cannot contain query or fragment")
    decoded_path = unquote(parts.path)
    for ch in decoded_path:
        if ord(ch) < 32 or ord(ch) == 127:
            raise InvalidPathError(
                "file:// URI decoded path contains forbidden control characters"
            )
    fs_path = url2pathname(parts.path)
    if not fs_path:
        raise InvalidPathError("file:// URI path cannot be empty")
    return Path(fs_path).expanduser().resolve()


def validate_chunk_bound(value: Any, *, name: str) -> int:
    """Validate chunk_size / buffer_size is an int in [1, MAX_CHUNK_SIZE]."""
    if type(value) is not int or value < 1 or value > MAX_CHUNK_SIZE:
        raise ValueError(f"{name} must be an int in [1, {MAX_CHUNK_SIZE}]")
    return value


class ObstoreStreamReader(io.RawIOBase):
    """RawIOBase adapter over obstore.ReadableFile translating errors and Bytes."""

    def __init__(
        self,
        store: Any,
        key: str,
        *,
        root_uri: str,
        buffer_size: int,
        size: int | None,
    ) -> None:
        self.key = key
        self.root_uri = root_uri
        self.reader: Any = None
        try:
            self.reader = obstore.open_reader(
                store, key, buffer_size=buffer_size, size=size
            )
        except Exception as exc:
            raise translate_obstore_error(
                exc, root_uri=root_uri, key=key, op="open_reader"
            ) from None

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def writable(self) -> bool:
        return False

    def read(self, size: int = -1) -> bytes:
        try:
            if size is None or size < 0:
                return bytes(self.reader.readall())
            return bytes(self.reader.read(size))
        except Exception as exc:
            raise translate_obstore_error(
                exc, root_uri=self.root_uri, key=self.key, op="open_reader"
            ) from None

    def readinto(self, b: Any) -> int:
        view = memoryview(b).cast("B")
        data = self.read(len(view))
        n = len(data)
        view[:n] = data
        return n

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        try:
            return int(self.reader.seek(offset, whence))
        except Exception as exc:
            raise translate_obstore_error(
                exc, root_uri=self.root_uri, key=self.key, op="open_reader"
            ) from None

    def tell(self) -> int:
        try:
            return int(self.reader.tell())
        except Exception as exc:
            raise translate_obstore_error(
                exc, root_uri=self.root_uri, key=self.key, op="open_reader"
            ) from None

    def close(self) -> None:
        if not self.closed:
            try:
                if self.reader is not None:
                    self.reader.close()
            finally:
                super().close()


class ObstoreBackend:
    """Default StorageBackend implementation powered by Rust's object_store via obstore."""

    def __init__(self, store: Any, *, root_uri: str | None = None) -> None:
        self.store = store
        self.sanitized_root_uri = (
            sanitize_uri(root_uri) if root_uri is not None else derive_store_uri(store)
        )
        self.local_root: Path | None = (
            Path(store.prefix).resolve() if isinstance(store, LocalStore) else None
        )

    @property
    def root_uri(self) -> str:
        """Sanitized, canonical root URI for this backend."""
        return self.sanitized_root_uri

    def __repr__(self) -> str:
        return f"ObstoreBackend(root_uri={self.sanitized_root_uri!r})"

    def guard_local(self, rel_path: str | None) -> None:
        """Enforce LocalSymlinkGuard when backed by LocalStore."""
        if self.local_root is not None:
            check_local_symlink_containment(self.local_root, rel_path)

    @contextmanager
    def acquire_local_cas_lock(self, key: str) -> Iterator[None]:
        """Acquire thread + OS file lock inside <resolved_root>/.kirin-locks/."""
        assert self.local_root is not None
        resolved_root = self.local_root
        lock_token = normalize_lock_token(key)
        thread_lock = get_thread_lock(resolved_root, lock_token)
        locks_dir = resolved_root / ".kirin-locks"
        lock_name = hashlib.sha256(lock_token.encode("utf-8")).hexdigest() + ".lock"
        lock_path = locks_dir / lock_name

        with thread_lock:
            # Verify .kirin-locks/ is a real directory and not a symlink/junction
            if is_link_or_junction(locks_dir):
                raise InvalidPathError(
                    "Symlink or junction detected at .kirin-locks directory"
                )
            dir_mode = 0o700
            file_mode = 0o600
            if sys.platform != "win32":
                try:
                    root_mode = os.stat(resolved_root).st_mode
                    if root_mode & 0o020:
                        dir_mode = 0o770
                        file_mode = 0o660
                except OSError as exc:
                    raise translate_obstore_error(
                        exc, root_uri=self.root_uri, key=key, op="lock"
                    ) from None

            try:
                os.makedirs(locks_dir, mode=dir_mode, exist_ok=True)
            except OSError as exc:
                raise translate_obstore_error(
                    exc, root_uri=self.root_uri, key=key, op="lock"
                ) from None

            if is_link_or_junction(locks_dir) or not locks_dir.is_dir():
                raise InvalidPathError(".kirin-locks is not a real directory")

            if sys.platform != "win32":
                if dir_mode == 0o700:
                    try:
                        st_dir = os.lstat(locks_dir)
                        if (
                            st_dir.st_mode & 0o077
                        ) != 0 and st_dir.st_uid == os.getuid():
                            os.chmod(locks_dir, 0o700)
                    except OSError:
                        pass
                flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
                try:
                    fd = os.open(lock_path, flags, file_mode)
                except OSError as exc:
                    raise translate_obstore_error(
                        exc, root_uri=self.root_uri, key=key, op="lock"
                    ) from None
                try:
                    st_file = os.fstat(fd)
                    if not stat.S_ISREG(st_file.st_mode):
                        raise InvalidPathError(
                            f"Lock target is not a regular file: {lock_name!r}"
                        )
                    deadline = time.monotonic() + LOCAL_LOCK_TIMEOUT_SECONDS
                    while True:
                        try:
                            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            break
                        except BlockingIOError:
                            if time.monotonic() >= deadline:
                                raise StorageError(
                                    f"Timed out waiting for local CAS lock on {self.root_uri} ({key!r})"
                                ) from None
                            time.sleep(0.01)
                        except OSError as exc:
                            raise translate_obstore_error(
                                exc, root_uri=self.root_uri, key=key, op="lock"
                            ) from None
                    try:
                        yield
                    finally:
                        try:
                            fcntl.flock(fd, fcntl.LOCK_UN)
                        except OSError:
                            pass
                finally:
                    os.close(fd)
            else:
                if is_link_or_junction(lock_path):
                    raise InvalidPathError(
                        f"Symlink or junction detected at lock file: {lock_name!r}"
                    )
                try:
                    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
                except OSError as exc:
                    raise translate_obstore_error(
                        exc, root_uri=self.root_uri, key=key, op="lock"
                    ) from None
                try:
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        raise InvalidPathError(
                            f"Lock target is not a regular file: {lock_name!r}"
                        )
                    if os.fstat(fd).st_size == 0:
                        os.lseek(fd, 0, os.SEEK_SET)
                        os.write(fd, b"\0")
                    deadline = time.monotonic() + LOCAL_LOCK_TIMEOUT_SECONDS
                    while True:
                        os.lseek(fd, 0, os.SEEK_SET)
                        try:
                            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                            break
                        except OSError as exc:
                            if time.monotonic() >= deadline:
                                raise StorageError(
                                    f"Timed out waiting for local CAS lock on {self.root_uri} ({key!r})"
                                ) from None
                            if exc.errno not in (errno.EACCES, errno.EDEADLK):
                                raise translate_obstore_error(
                                    exc, root_uri=self.root_uri, key=key, op="lock"
                                ) from None
                            time.sleep(0.01)
                    try:
                        yield
                    finally:
                        try:
                            os.lseek(fd, 0, os.SEEK_SET)
                            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                        except OSError:
                            pass
                finally:
                    os.close(fd)

    def head(self, key: str) -> ObjectInfo:
        valid_key = validate_storage_key(key)
        self.guard_local(valid_key)
        try:
            raw = obstore.head(self.store, valid_key)
            return from_obstore_meta(raw)
        except Exception as exc:
            raise translate_obstore_error(
                exc, root_uri=self.root_uri, key=valid_key, op="head"
            ) from None

    def exists(self, key: str) -> bool:
        valid_key = validate_storage_key(key)
        self.guard_local(valid_key)
        try:
            obstore.head(self.store, valid_key)
            return True
        except (FileNotFoundError, obs_exc.NotFoundError):
            return False
        except Exception as exc:
            raise translate_obstore_error(
                exc, root_uri=self.root_uri, key=valid_key, op="exists"
            ) from None

    def get_bytes(
        self,
        key: str,
        *,
        max_bytes: int | None = None,
    ) -> GetResponse:
        valid_key = validate_storage_key(key)
        if max_bytes is not None and (type(max_bytes) is not int or max_bytes < 1):
            raise ValueError("max_bytes must be an int >= 1 or None")
        self.guard_local(valid_key)
        try:
            res = obstore.get(self.store, valid_key)
            raw_meta = res.meta
            if max_bytes is not None and raw_meta["size"] > max_bytes:
                raise PayloadTooLargeError(
                    f"Object {valid_key!r} ({raw_meta['size']} bytes) exceeds max_bytes ({max_bytes})"
                )
            chunks: list[bytes] = []
            total = 0
            for chunk in res.stream():
                raw_chunk = bytes(chunk)
                total += len(raw_chunk)
                if max_bytes is not None and total > max_bytes:
                    raise PayloadTooLargeError(
                        f"Streamed bytes for {valid_key!r} exceeded max_bytes ({max_bytes})"
                    )
                chunks.append(raw_chunk)
            data = b"".join(chunks)
            version_override = (
                hashlib.sha256(data).hexdigest()
                if self.local_root is not None
                else None
            )
            info = from_obstore_meta(raw_meta, version_override=version_override)
            return GetResponse(data=data, info=info)
        except PayloadTooLargeError:
            raise
        except Exception as exc:
            raise translate_obstore_error(
                exc, root_uri=self.root_uri, key=valid_key, op="get_bytes"
            ) from None

    @contextmanager
    def get_stream(
        self,
        key: str,
        *,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
    ) -> Iterator[Iterator[bytes]]:
        valid_key = validate_storage_key(key)
        validate_chunk_bound(chunk_size, name="chunk_size")
        self.guard_local(valid_key)
        try:
            res = obstore.get(self.store, valid_key)
        except Exception as exc:
            raise translate_obstore_error(
                exc, root_uri=self.root_uri, key=valid_key, op="get_stream"
            ) from None

        def chunk_iter() -> Iterator[bytes]:
            try:
                for chunk in res.stream(min_chunk_size=chunk_size):
                    yield bytes(chunk)
            except Exception as exc:
                raise translate_obstore_error(
                    exc, root_uri=self.root_uri, key=valid_key, op="get_stream"
                ) from None

        yield chunk_iter()

    @contextmanager
    def open_reader(
        self,
        key: str,
        *,
        buffer_size: int = DEFAULT_BUFFER_SIZE,
        size: int | None = None,
    ) -> Iterator[BinaryIO]:
        valid_key = validate_storage_key(key)
        validate_chunk_bound(buffer_size, name="buffer_size")
        if size is not None and (type(size) is not int or size < 0):
            raise ValueError("size must be an int >= 0 or None")
        self.guard_local(valid_key)
        raw_reader = ObstoreStreamReader(
            self.store,
            valid_key,
            root_uri=self.root_uri,
            buffer_size=buffer_size,
            size=size,
        )
        buffered = io.BufferedReader(raw_reader, buffer_size=buffer_size)
        try:
            yield buffered  # type: ignore[misc]
        finally:
            buffered.close()

    def put_if_absent(
        self,
        key: str,
        data: bytes | Iterable[bytes],
        *,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
    ) -> ObjectVersion:
        valid_key = validate_storage_key(key)
        validate_chunk_bound(chunk_size, name="chunk_size")
        self.guard_local(valid_key)

        def do_put() -> ObjectVersion:
            self.guard_local(valid_key)
            is_bytes = isinstance(data, bytes)
            stream_exc: list[BaseException] = []

            if is_bytes:
                payload: Any = data
            else:

                def tracked_iter() -> Iterator[bytes]:
                    try:
                        for chunk in data:
                            yield chunk
                    except BaseException as err:
                        stream_exc.append(err)
                        raise

                payload = tracked_iter()

            try:
                res = obstore.put(
                    self.store,
                    valid_key,
                    payload,
                    mode="create",
                    chunk_size=chunk_size,
                )
            except BaseException as exc:
                if stream_exc:
                    raise stream_exc[0] from None
                if isinstance(exc, Exception):
                    raise translate_obstore_error(
                        exc,
                        root_uri=self.root_uri,
                        key=valid_key,
                        op="put_if_absent",
                    ) from None
                raise

            version_override = (
                hashlib.sha256(data).hexdigest()
                if (self.local_root is not None and is_bytes)
                else None
            )
            return from_obstore_put_result(res, version_override=version_override)

        if self.local_root is not None and is_mutable_head_key(valid_key):
            with self.acquire_local_cas_lock(valid_key):
                return do_put()
        return do_put()

    def put_if_match(
        self,
        key: str,
        data: bytes,
        expected_version: ObjectVersion,
    ) -> ObjectVersion:
        valid_key = validate_storage_key(key)
        if not isinstance(data, bytes):
            raise TypeError(
                f"put_if_match data must be bytes, got {type(data).__name__}"
            )
        if expected_version.e_tag is None and expected_version.version is None:
            raise ValueError(
                "expected_version must contain at least one of e_tag or version"
            )

        if self.local_root is not None:
            with self.acquire_local_cas_lock(valid_key):
                self.guard_local(valid_key)
                try:
                    raw_meta = obstore.head(self.store, valid_key)
                except (FileNotFoundError, obs_exc.NotFoundError):
                    raise PreconditionFailedError(
                        f"Key {valid_key!r} does not exist on {self.root_uri}"
                    ) from None
                except Exception as exc:
                    raise translate_obstore_error(
                        exc, root_uri=self.root_uri, key=valid_key, op="put_if_match"
                    ) from None

                current_info = from_obstore_meta(raw_meta)
                if (
                    expected_version.e_tag is not None
                    and current_info.version.e_tag != expected_version.e_tag
                ):
                    raise PreconditionFailedError(
                        f"ETag mismatch on {self.root_uri} ({valid_key!r})"
                    )

                if expected_version.version is not None:
                    if is_mutable_head_key(valid_key):
                        try:
                            curr_resp = self.get_bytes(
                                valid_key, max_bytes=HEAD_MAX_BYTES
                            )
                        except PayloadTooLargeError as exc:
                            raise CorruptManifestError(
                                f"Existing mutable head {valid_key!r} exceeds HEAD_MAX_BYTES"
                            ) from exc
                        actual_digest = hashlib.sha256(curr_resp.data).hexdigest()
                    else:
                        hasher = hashlib.sha256()
                        with self.get_stream(valid_key) as chunks:
                            for chunk in chunks:
                                hasher.update(chunk)
                        actual_digest = hasher.hexdigest()

                    if actual_digest != expected_version.version:
                        raise PreconditionFailedError(
                            f"Content digest mismatch on {self.root_uri} ({valid_key!r})"
                        )

                try:
                    res = obstore.put(self.store, valid_key, data, mode="overwrite")
                except Exception as exc:
                    raise translate_obstore_error(
                        exc, root_uri=self.root_uri, key=valid_key, op="put_if_match"
                    ) from None
                return from_obstore_put_result(
                    res, version_override=hashlib.sha256(data).hexdigest()
                )

        # Cloud & MemoryStore native conditional put
        update_mode = to_obstore_update_mode(expected_version)
        try:
            res = obstore.put(
                self.store,
                valid_key,
                data,
                mode=update_mode,  # type: ignore[arg-type]
            )
            return from_obstore_put_result(res)
        except (FileNotFoundError, obs_exc.NotFoundError):
            raise PreconditionFailedError(
                f"Key {valid_key!r} does not exist on {self.root_uri}"
            ) from None
        except Exception as exc:
            raise translate_obstore_error(
                exc, root_uri=self.root_uri, key=valid_key, op="put_if_match"
            ) from None

    def delete(self, key: str, *, missing_ok: bool = True) -> None:
        valid_key = validate_storage_key(key)
        self.guard_local(valid_key)

        def do_delete() -> None:
            self.guard_local(valid_key)
            if not missing_ok:
                try:
                    obstore.head(self.store, valid_key)
                except (FileNotFoundError, obs_exc.NotFoundError):
                    raise ObjectNotFoundError(
                        f"Object {valid_key!r} not found on {self.root_uri}"
                    ) from None
                except Exception as exc:
                    raise translate_obstore_error(
                        exc, root_uri=self.root_uri, key=valid_key, op="delete"
                    ) from None
            try:
                obstore.delete(self.store, valid_key)
            except (FileNotFoundError, obs_exc.NotFoundError):
                if not missing_ok:
                    raise ObjectNotFoundError(
                        f"Object {valid_key!r} not found on {self.root_uri}"
                    ) from None
            except Exception as exc:
                raise translate_obstore_error(
                    exc, root_uri=self.root_uri, key=valid_key, op="delete"
                ) from None

        if self.local_root is not None and is_mutable_head_key(valid_key):
            with self.acquire_local_cas_lock(valid_key):
                do_delete()
        else:
            do_delete()

    def delete_many(
        self,
        keys: Sequence[str],
        *,
        missing_ok: bool = True,
    ) -> None:
        if not keys:
            return
        validated_keys = [validate_storage_key(k) for k in keys]
        for valid_key in validated_keys:
            self.guard_local(valid_key)

        def do_batches() -> None:
            if not missing_ok:
                # Bulk delete is silent for missing keys on S3/Memory, so verify
                # existence upfront to honor missing_ok=False (matching delete()).
                for valid_key in validated_keys:
                    try:
                        obstore.head(self.store, valid_key)
                    except (FileNotFoundError, obs_exc.NotFoundError):
                        raise ObjectNotFoundError(
                            f"Object {valid_key!r} not found on {self.root_uri}"
                        ) from None
                    except Exception as exc:
                        raise translate_obstore_error(
                            exc, root_uri=self.root_uri, key=valid_key, op="delete_many"
                        ) from None
            for start in range(0, len(validated_keys), DELETE_BATCH_SIZE):
                batch = validated_keys[start : start + DELETE_BATCH_SIZE]
                try:
                    obstore.delete(self.store, batch)
                except (FileNotFoundError, obs_exc.NotFoundError):
                    if not missing_ok:
                        raise ObjectNotFoundError(
                            f"One or more objects not found during delete_many on {self.root_uri}"
                        ) from None
                    for single_key in batch:
                        try:
                            obstore.delete(self.store, single_key)
                        except (FileNotFoundError, obs_exc.NotFoundError):
                            continue
                        except Exception as exc:
                            raise translate_obstore_error(
                                exc,
                                root_uri=self.root_uri,
                                key=single_key,
                                op="delete_many",
                            ) from None
                except Exception as exc:
                    raise translate_obstore_error(
                        exc, root_uri=self.root_uri, op="delete_many"
                    ) from None

        if self.local_root is not None:
            mutable_keys = sorted({k for k in validated_keys if is_mutable_head_key(k)})
            with ExitStack() as stack:
                for mkey in mutable_keys:
                    stack.enter_context(self.acquire_local_cas_lock(mkey))
                do_batches()
        else:
            do_batches()

    def list_prefix(self, prefix: str = "") -> Iterator[ObjectInfo]:
        norm_prefix = validate_storage_prefix(prefix)
        self.guard_local(norm_prefix)
        try:
            stream = obstore.list(self.store, norm_prefix)
            for batch in stream:
                for raw in batch:
                    path = raw["path"]
                    if is_internal_hidden_path(path):
                        continue
                    if not matches_segment_prefix(path, norm_prefix):
                        continue
                    self.guard_local(path)
                    yield from_obstore_meta(raw)
        except InvalidPathError:
            raise
        except Exception as exc:
            raise translate_obstore_error(
                exc, root_uri=self.root_uri, key=norm_prefix or "", op="list_prefix"
            ) from None

    def list_with_delimiter(self, prefix: str = "") -> ListDelimiterResult:
        norm_prefix = validate_storage_prefix(prefix)
        self.guard_local(norm_prefix)
        query_prefix = f"{norm_prefix}/" if norm_prefix is not None else None
        try:
            raw = obstore.list_with_delimiter(self.store, query_prefix)
        except Exception as exc:
            raise translate_obstore_error(
                exc,
                root_uri=self.root_uri,
                key=norm_prefix or "",
                op="list_with_delimiter",
            ) from None

        prefixes: list[str] = []
        for p in raw["common_prefixes"]:
            clean_p = p.rstrip("/")
            if is_internal_hidden_path(clean_p):
                continue
            if not matches_segment_prefix(clean_p, norm_prefix):
                continue
            self.guard_local(clean_p)
            prefixes.append(clean_p)

        objects: list[ObjectInfo] = []
        for item in raw["objects"]:
            path = item["path"]
            if is_internal_hidden_path(path):
                continue
            if not matches_segment_prefix(path, norm_prefix):
                continue
            self.guard_local(path)
            objects.append(from_obstore_meta(item))

        return ListDelimiterResult(
            common_prefixes=tuple(prefixes),
            objects=tuple(objects),
        )


def warn_on_insecure_options(
    options: Mapping[str, Any], *, sanitized_root: str
) -> None:
    """Emit loguru warnings (no secrets) when TLS/HTTP downgrade flags are set."""
    client_opts = options.get("client_options")
    client_map = client_opts if isinstance(client_opts, Mapping) else {}
    for flag in ("allow_invalid_certificates", "allow_http"):
        if options.get(flag) is True or client_map.get(flag) is True:
            logger.warning(
                "Insecure transport option {!r} enabled for {}",
                flag,
                sanitized_root,
            )


def build_cloud_store(
    uri: str,
    storage_options: Mapping[str, Any] | None,
    *,
    sanitized_root: str,
) -> Any:
    """Construct cloud obstore store without retaining or logging credentials."""
    merged: dict[str, Any] = dict(storage_options) if storage_options else {}
    raw_client_opts = merged.get("client_options")
    if raw_client_opts is None:
        client_opts: dict[str, Any] = {}
    elif isinstance(raw_client_opts, Mapping):
        client_opts = dict(raw_client_opts)
    else:
        raise StorageConfigError("storage_options['client_options'] must be a mapping")

    client_opts.setdefault("connect_timeout", DEFAULT_CONNECT_TIMEOUT)
    client_opts.setdefault("timeout", DEFAULT_REQUEST_TIMEOUT)
    merged["client_options"] = client_opts

    warn_on_insecure_options(merged, sanitized_root=sanitized_root)

    try:
        return from_url(uri, **merged)
    except Exception as exc:
        raise translate_obstore_error(
            exc, root_uri=sanitized_root, op="resolve_backend"
        ) from None


def resolve_backend(
    root: str | Path | StorageBackend | Any,
    *,
    storage_options: Mapping[str, Any] | None = None,
) -> StorageBackend:
    """Resolve a URI, local Path, obstore ObjectStore, or StorageBackend."""
    has_options = bool(storage_options)

    if isinstance(root, ObstoreBackend) or isinstance(root, StorageBackend):
        if has_options:
            raise StorageConfigError(
                "storage_options cannot be passed with an existing StorageBackend"
            )
        return root

    if isinstance(
        root, (LocalStore, MemoryStore, S3Store, GCSStore, AzureStore, HTTPStore)
    ):
        if has_options:
            raise StorageConfigError(
                "storage_options cannot be passed with an injected obstore store"
            )
        return ObstoreBackend(root)

    if isinstance(root, Path):
        if has_options:
            raise StorageConfigError(
                "storage_options is not supported for local filesystem paths"
            )
        resolved = root.expanduser().resolve()
        try:
            store = LocalStore(resolved, mkdir=True, automatic_cleanup=False)
        except Exception as exc:
            raise translate_obstore_error(
                exc, root_uri=sanitize_uri(resolved.as_uri()), op="resolve_backend"
            ) from None
        return ObstoreBackend(store, root_uri=sanitize_uri(resolved.as_uri()))

    if type(root) is not str:
        raise StorageConfigError(
            f"Unsupported root type: {type(root).__name__}; expected str, Path, "
            "StorageBackend, or obstore ObjectStore"
        )

    scheme_match = SCHEME_RE.match(root)
    if scheme_match is None:
        if has_options:
            raise StorageConfigError(
                "storage_options is not supported for local filesystem paths"
            )
        resolved = Path(root).expanduser().resolve()
        try:
            store = LocalStore(resolved, mkdir=True, automatic_cleanup=False)
        except Exception as exc:
            raise translate_obstore_error(
                exc, root_uri=sanitize_uri(resolved.as_uri()), op="resolve_backend"
            ) from None
        return ObstoreBackend(store, root_uri=sanitize_uri(resolved.as_uri()))

    scheme = scheme_match.group(1).lower()

    if scheme == "file":
        if has_options:
            raise StorageConfigError(
                "storage_options is not supported for file:// URIs"
            )
        resolved = parse_strict_file_uri(root)
        try:
            store = LocalStore(resolved, mkdir=True, automatic_cleanup=False)
        except Exception as exc:
            raise translate_obstore_error(
                exc, root_uri=sanitize_uri(resolved.as_uri()), op="resolve_backend"
            ) from None
        return ObstoreBackend(store, root_uri=sanitize_uri(resolved.as_uri()))

    if scheme == "memory":
        if has_options:
            raise StorageConfigError(
                "storage_options is not supported for memory:// URIs"
            )
        mem = MemoryStore()
        return ObstoreBackend(mem, root_uri=get_memory_store_uri(mem))

    if scheme in CLOUD_SCHEMES:
        parts = urlsplit(root)
        if "@" in parts.netloc or parts.query or parts.fragment:
            raise StorageConfigError(
                "Cloud URIs must not contain embedded userinfo, query strings, or fragments"
            )
        sanitized = sanitize_uri(root)
        cloud_store = build_cloud_store(root, storage_options, sanitized_root=sanitized)
        return ObstoreBackend(cloud_store, root_uri=sanitized)

    raise StorageConfigError(
        f"Unsupported URI scheme {scheme!r}; supported schemes are local paths, "
        "file://, memory://, s3://, s3a://, gs://, az://, azure://, abfs://, abfss://"
    )
