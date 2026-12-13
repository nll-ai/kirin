"""BlobStore: streaming chunked SHA-256 upload/read with Pass-2 TOCTOU verification.

@spec ENG-BLOB-001, ENG-BLOB-002, ENG-BLOB-003, ENG-BLOB-010, ENG-BLOB-011,
      ENG-BLOB-012, ENG-BLOB-013, ENG-BLOB-014, ENG-BLOB-015, ENG-BLOB-016,
      ENG-BLOB-017, ENG-BLOB-018, ENG-BLOB-019, ENG-BLOB-020, ENG-BLOB-021,
      ENG-BLOB-030, ENG-BLOB-031, ENG-BLOB-032, ENG-BLOB-033, ENG-BLOB-034,
      ENG-BLOB-035, ENG-BLOB-036, ENG-BLOB-037, ENG-BLOB-038, ENG-BLOB-039
"""

from __future__ import annotations

import errno
import hashlib
import io
import os
import stat
import sys
import tempfile
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, BinaryIO

from kirin.engine.types import BlobRef
from kirin.exceptions import (
    IntegrityError,
    InvalidPathError,
    ObjectAlreadyExistsError,
    ObjectNotFoundError,
    PayloadTooLargeError,
)
from kirin.storage.backend import StorageBackend
from kirin.storage.layout import blob_key, validate_sha256
from kirin.storage.types import (
    DEFAULT_BUFFER_SIZE,
    DEFAULT_CHUNK_SIZE,
    MAX_CHUNK_SIZE,
)

if sys.platform != "win32":
    import fcntl


def is_link_or_junction(path: Path) -> bool:
    """Return True if path is a symlink or Windows junction."""
    if os.path.islink(path):
        return True
    isjunction = getattr(os.path, "isjunction", None)
    if isjunction is not None and isjunction(path):
        return True
    return False


def check_dest_and_create_parents(dest_path: Path) -> None:
    """Reject symlink dest_path and symlinked newly-created parent components."""
    if is_link_or_junction(dest_path):
        raise InvalidPathError(f"Destination path cannot be a symlink: {dest_path!r}")
    parent = dest_path.parent
    # Find deepest existing ancestor
    missing_parts: list[str] = []
    probe = parent
    while not probe.exists() and not is_link_or_junction(probe):
        missing_parts.append(probe.name)
        if probe.parent == probe:
            break
        probe = probe.parent
    if is_link_or_junction(probe) and not probe.is_dir():
        raise InvalidPathError(f"Destination parent is a broken symlink: {probe!r}")
    cur = probe.resolve()
    for part in reversed(missing_parts):
        cur = cur / part
        if is_link_or_junction(cur):
            raise InvalidPathError(
                f"Newly created parent directory is a symlink: {cur!r}"
            )
        cur.mkdir(exist_ok=True)
        if is_link_or_junction(cur):
            raise InvalidPathError(
                f"Newly created parent directory became a symlink: {cur!r}"
            )


def publish_temp_file(tmp_path: Path, dest_path: Path, *, overwrite: bool) -> None:
    """Atomically publish sibling temp file to dest_path.

    Note: on POSIX filesystems that lack hardlink support (EXDEV/EPERM/ENOTSUP),
    overwrite=False falls back to a lexists check plus os.replace (documented
    residual race on link-less filesystems).
    """
    if overwrite:
        os.replace(tmp_path, dest_path)
        return
    if sys.platform == "win32":
        os.rename(tmp_path, dest_path)
        return
    try:
        os.link(tmp_path, dest_path)
        os.unlink(tmp_path)
    except FileExistsError:
        raise
    except OSError as exc:
        if exc.errno in (errno.EXDEV, errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP):
            if os.path.lexists(dest_path):
                raise FileExistsError(str(dest_path)) from None
            os.replace(tmp_path, dest_path)
            return
        raise


class BlobStore:
    """Stateless streaming content-addressed blob store over a StorageBackend."""

    def __init__(
        self,
        backend: StorageBackend,
        *,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
    ) -> None:
        if type(chunk_size) is not int or chunk_size < 1 or chunk_size > MAX_CHUNK_SIZE:
            raise ValueError(f"chunk_size must be an int in [1, {MAX_CHUNK_SIZE}]")
        self.backend = backend
        self.transfer_chunk_size = chunk_size

    @property
    def chunk_size(self) -> int:
        """Configured chunk size in bytes for streaming hashing and transfers."""
        return self.transfer_chunk_size

    def verify_remote_existing_size(self, key: str, expected_size: int) -> bool:
        """Check whether key exists in storage; verify size matches if present."""
        try:
            info = self.backend.head(key)
        except ObjectNotFoundError:
            return False
        if info.size != expected_size:
            raise IntegrityError(
                f"Existing blob at {key!r} has size {info.size}, expected {expected_size}"
            )
        return True

    def upload_from_seekable_handle(
        self,
        fh: BinaryIO,
        *,
        start_pos: int,
    ) -> BlobRef:
        """Two-pass hash + verified streaming upload from an open seekable handle."""
        hasher = hashlib.sha256()
        expected_size = 0
        while True:
            chunk = fh.read(self.transfer_chunk_size)
            if not chunk:
                break
            if not isinstance(chunk, (bytes, bytearray, memoryview)):
                raise TypeError(
                    f"Binary stream yielded {type(chunk).__name__}, expected bytes"
                )
            raw = bytes(chunk)
            hasher.update(raw)
            expected_size += len(raw)

        expected_hash = hasher.hexdigest()
        key = blob_key(expected_hash)
        if self.verify_remote_existing_size(key, expected_size):
            return BlobRef(hash=expected_hash, size=expected_size, deduplicated=True)

        fh.seek(start_pos)

        def verifying_iter() -> Iterator[bytes]:
            pass2_hasher = hashlib.sha256()
            pass2_bytes = 0
            while True:
                chunk = fh.read(self.transfer_chunk_size)
                if not chunk:
                    break
                if not isinstance(chunk, (bytes, bytearray, memoryview)):
                    raise TypeError(
                        f"Binary stream yielded {type(chunk).__name__}, expected bytes"
                    )
                raw = bytes(chunk)
                pass2_bytes += len(raw)
                if pass2_bytes > expected_size:
                    raise IntegrityError(
                        f"Source grew during Pass-2 upload for {expected_hash[:8]!r}"
                    )
                pass2_hasher.update(raw)
                yield raw
            if (
                pass2_bytes != expected_size
                or pass2_hasher.hexdigest() != expected_hash
            ):
                raise IntegrityError(
                    f"Source mutated between Pass 1 and Pass 2 for {expected_hash[:8]!r}"
                )

        try:
            self.backend.put_if_absent(
                key, verifying_iter(), chunk_size=self.transfer_chunk_size
            )
            return BlobRef(hash=expected_hash, size=expected_size, deduplicated=False)
        except ObjectAlreadyExistsError:
            info = self.backend.head(key)
            if info.size != expected_size:
                raise IntegrityError(
                    f"Concurrent blob at {key!r} has size {info.size}, "
                    f"expected {expected_size}"
                ) from None
            return BlobRef(hash=expected_hash, size=expected_size, deduplicated=True)

    def put_blob(
        self,
        source: Path | bytes | BinaryIO,
        *,
        max_spool_bytes: int | None = None,
    ) -> BlobRef:
        """Hash and upload source bytes/file/stream with deduplication and verification."""
        if max_spool_bytes is not None and (
            type(max_spool_bytes) is not int or max_spool_bytes < 1
        ):
            raise ValueError("max_spool_bytes must be an int >= 1 or None")

        if isinstance(source, bytes):
            expected_hash = hashlib.sha256(source).hexdigest()
            expected_size = len(source)
            key = blob_key(expected_hash)
            if self.verify_remote_existing_size(key, expected_size):
                return BlobRef(
                    hash=expected_hash, size=expected_size, deduplicated=True
                )
            try:
                self.backend.put_if_absent(
                    key, source, chunk_size=self.transfer_chunk_size
                )
                return BlobRef(
                    hash=expected_hash, size=expected_size, deduplicated=False
                )
            except ObjectAlreadyExistsError:
                info = self.backend.head(key)
                if info.size != expected_size:
                    raise IntegrityError(
                        f"Concurrent blob at {key!r} has size {info.size}, "
                        f"expected {expected_size}"
                    ) from None
                return BlobRef(
                    hash=expected_hash, size=expected_size, deduplicated=True
                )

        if isinstance(source, Path):
            if sys.platform != "win32":
                flags = (
                    os.O_RDONLY
                    | getattr(os, "O_NONBLOCK", 0)
                    | getattr(os, "O_CLOEXEC", 0)
                )
                try:
                    raw_fd = os.open(source, flags)
                except IsADirectoryError as exc:
                    raise InvalidPathError(
                        f"Cannot upload directory as file: {source!r}"
                    ) from exc
                except (FileNotFoundError, PermissionError):
                    raise
                except OSError as exc:
                    if exc.errno in (errno.ENXIO, errno.EOPNOTSUPP, errno.EINVAL):
                        raise InvalidPathError(
                            f"Source is not a regular file: {source!r}"
                        ) from exc
                    raise

                try:
                    st = os.fstat(raw_fd)
                    if not stat.S_ISREG(st.st_mode):
                        raise InvalidPathError(
                            f"Source is not a regular file: {source!r}"
                        )
                    if hasattr(os, "O_NONBLOCK"):
                        curr_flags = fcntl.fcntl(raw_fd, fcntl.F_GETFL)
                        fcntl.fcntl(
                            raw_fd,
                            fcntl.F_SETFL,
                            curr_flags & ~os.O_NONBLOCK,
                        )
                    fh = os.fdopen(raw_fd, "rb")
                except BaseException:
                    os.close(raw_fd)
                    raise

                with fh:
                    return self.upload_from_seekable_handle(fh, start_pos=0)
            else:
                st = os.stat(source)
                if not stat.S_ISREG(st.st_mode):
                    raise InvalidPathError(f"Source is not a regular file: {source!r}")
                with open(source, "rb") as fh:
                    if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                        raise InvalidPathError(
                            f"Source is not a regular file: {source!r}"
                        )
                    return self.upload_from_seekable_handle(fh, start_pos=0)

        if isinstance(source, (str, io.TextIOBase)) or not callable(
            getattr(source, "read", None)
        ):
            raise TypeError(
                f"Unsupported blob source type {type(source).__name__}; "
                "expected Path, bytes, or readable binary stream"
            )

        is_seekable = bool(
            callable(getattr(source, "seekable", None)) and source.seekable()
        )
        if is_seekable:
            start_pos = int(source.tell())
            return self.upload_from_seekable_handle(source, start_pos=start_pos)

        # Non-seekable stream: spool privately into 0o600 TemporaryFile
        with tempfile.TemporaryFile() as spool:
            hasher = hashlib.sha256()
            expected_size = 0
            while True:
                chunk = source.read(self.transfer_chunk_size)
                if not chunk:
                    break
                if not isinstance(chunk, (bytes, bytearray, memoryview)):
                    raise TypeError(
                        f"Binary stream yielded {type(chunk).__name__}, expected bytes"
                    )
                raw = bytes(chunk)
                expected_size += len(raw)
                if max_spool_bytes is not None and expected_size > max_spool_bytes:
                    raise PayloadTooLargeError(
                        f"Non-seekable stream exceeded max_spool_bytes ({max_spool_bytes})"
                    )
                hasher.update(raw)
                spool.write(raw)

            spool.flush()
            spool.seek(0)
            expected_hash = hasher.hexdigest()
            key = blob_key(expected_hash)
            if self.verify_remote_existing_size(key, expected_size):
                return BlobRef(
                    hash=expected_hash, size=expected_size, deduplicated=True
                )

            def spool_iter() -> Iterator[bytes]:
                pass2_hasher = hashlib.sha256()
                pass2_bytes = 0
                while True:
                    chunk = spool.read(self.transfer_chunk_size)
                    if not chunk:
                        break
                    pass2_bytes += len(chunk)
                    if pass2_bytes > expected_size:
                        raise IntegrityError("Spool grew during upload")
                    pass2_hasher.update(chunk)
                    yield chunk
                if (
                    pass2_bytes != expected_size
                    or pass2_hasher.hexdigest() != expected_hash
                ):
                    raise IntegrityError("Spool mutated during upload")

            try:
                self.backend.put_if_absent(
                    key, spool_iter(), chunk_size=self.transfer_chunk_size
                )
                return BlobRef(
                    hash=expected_hash, size=expected_size, deduplicated=False
                )
            except ObjectAlreadyExistsError:
                info = self.backend.head(key)
                if info.size != expected_size:
                    raise IntegrityError(
                        f"Concurrent blob at {key!r} has size {info.size}, "
                        f"expected {expected_size}"
                    ) from None
                return BlobRef(
                    hash=expected_hash, size=expected_size, deduplicated=True
                )

    def validate_read_args(self, expected_hash: str, expected_size: int) -> str:
        """Validate hash and non-negative exact int size for blob read operations."""
        valid_hash = validate_sha256(expected_hash)
        if type(expected_size) is not int or expected_size < 0:
            raise ValueError("expected_size must be an int >= 0")
        return valid_hash

    @contextmanager
    def iter_verified_chunks(
        self,
        expected_hash: str,
        expected_size: int,
        *,
        chunk_size: int | None = None,
    ) -> Iterator[Iterator[bytes]]:
        """Stream chunks verifying running length and full SHA-256 at EOF."""
        valid_hash = self.validate_read_args(expected_hash, expected_size)
        eff_chunk = self.transfer_chunk_size if chunk_size is None else chunk_size
        key = blob_key(valid_hash)

        with self.backend.get_stream(key, chunk_size=eff_chunk) as stream:

            def verified_iter() -> Iterator[bytes]:
                hasher = hashlib.sha256()
                bytes_read = 0
                for chunk in stream:
                    bytes_read += len(chunk)
                    if bytes_read > expected_size:
                        raise IntegrityError(
                            f"Blob {valid_hash[:8]!r} exceeded expected size {expected_size}"
                        )
                    hasher.update(chunk)
                    yield chunk
                if bytes_read != expected_size:
                    raise IntegrityError(
                        f"Blob {valid_hash[:8]!r} truncated: got {bytes_read} bytes, "
                        f"expected {expected_size}"
                    )
                if hasher.hexdigest() != valid_hash:
                    raise IntegrityError(
                        f"Blob {valid_hash[:8]!r} SHA-256 verification failed"
                    )

            yield verified_iter()

    def read_verified_bytes(
        self,
        expected_hash: str,
        expected_size: int,
        *,
        max_bytes: int | None = None,
    ) -> bytes:
        """Read entire blob into memory, returning bytes only after EOF verification."""
        valid_hash = self.validate_read_args(expected_hash, expected_size)
        if max_bytes is not None and (type(max_bytes) is not int or max_bytes < 1):
            raise ValueError("max_bytes must be an int >= 1 or None")
        if max_bytes is not None and expected_size > max_bytes:
            raise PayloadTooLargeError(
                f"Blob {valid_hash[:8]!r} ({expected_size} bytes) exceeds "
                f"max_bytes ({max_bytes})"
            )
        chunks: list[bytes] = []
        with self.iter_verified_chunks(valid_hash, expected_size) as stream:
            for chunk in stream:
                chunks.append(chunk)
        return b"".join(chunks)

    def download_verified(
        self,
        expected_hash: str,
        expected_size: int,
        dest_path: Path,
        *,
        overwrite: bool = False,
    ) -> Path:
        """Stream blob into a sibling 0o600 temp file, verify SHA-256, and publish."""
        valid_hash = self.validate_read_args(expected_hash, expected_size)
        if type(overwrite) is not bool:
            raise ValueError("overwrite must be a bool")
        dest = Path(dest_path)
        if is_link_or_junction(dest):
            raise InvalidPathError(f"Destination path cannot be a symlink: {dest!r}")
        if not overwrite and os.path.lexists(dest):
            raise FileExistsError(f"Destination already exists: {dest!r}")

        check_dest_and_create_parents(dest)
        tmp_path = dest.parent / f".kirin-dl-{uuid.uuid4().hex}"
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
        raw_fd = os.open(tmp_path, flags, 0o600)
        try:
            with os.fdopen(raw_fd, "wb") as fh:
                with self.iter_verified_chunks(valid_hash, expected_size) as stream:
                    for chunk in stream:
                        fh.write(chunk)
                fh.flush()
            publish_temp_file(tmp_path, dest, overwrite=overwrite)
            return dest
        finally:
            try:
                if os.path.lexists(tmp_path):
                    os.unlink(tmp_path)
            except OSError:
                pass

    def open_unverified_reader(
        self,
        expected_hash: str,
        expected_size: int,
        *,
        buffer_size: int = DEFAULT_BUFFER_SIZE,
    ) -> Any:
        """Explicit opt-in unverified remote range reader over StorageBackend."""
        valid_hash = self.validate_read_args(expected_hash, expected_size)
        return self.backend.open_reader(
            blob_key(valid_hash),
            buffer_size=buffer_size,
            size=expected_size,
        )
