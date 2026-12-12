"""Immutable Commit and File public facades.

@spec API-FILE-001, API-FILE-002, API-FILE-003, API-FILE-004, API-FILE-005,
      API-FILE-006, API-FILE-007, API-FILE-008, API-FILE-009, API-FILE-010,
      API-FILE-011, API-FILE-012, API-FILE-013, API-FILE-020, API-FILE-021,
      API-FILE-022, API-FILE-023, API-FILE-024, API-FILE-030
"""

from __future__ import annotations

import io
import os
from collections.abc import Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from datetime import datetime
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Any, BinaryIO, Literal, TextIO

from loguru import logger

from kirin.cache.materialize import (
    LocalFileView,
    copy_or_reflink,
    materialize_commit,
)
from kirin.cache.store import LocalCache, is_link_or_junction, open_verified_blob
from kirin.cache.types import LinkMode, MaterializeReport, ViewLinkMode
from kirin.engine.blobs import BlobStore
from kirin.engine.commits import diff_commits
from kirin.engine.types import CommitDiff
from kirin.exceptions import (
    CacheEntryTooLargeError,
    CachePermissionError,
    CommitFileNotFoundError,
    IntegrityError,
    InvalidPathError,
    PayloadTooLargeError,
    StorageError,
)
from kirin.storage.canonical_json import dumps_jcs
from kirin.storage.layout import normalize_logical_path
from kirin.storage.manifests import CommitManifest, FileEntry
from kirin.storage.types import DEFAULT_BUFFER_SIZE, DEFAULT_CHUNK_SIZE


def prepare_download_destination(dest: Path, *, overwrite: bool) -> Path:
    """Enforce Step 1-3 download_to containment and return expected canonical dest."""
    if is_link_or_junction(dest):
        raise InvalidPathError(
            f"Destination path cannot be a symlink or junction: {dest!r}"
        )
    if not overwrite and os.path.lexists(dest):
        raise FileExistsError(f"Destination already exists: {dest!r}")

    # Walk upward from dest.parent to find deepest existing ancestor
    tail_parts: list[str] = []
    probe = dest.parent
    while not probe.exists() and not is_link_or_junction(probe):
        part = probe.name
        if part == "..":
            raise InvalidPathError(
                f"Destination non-existent tail cannot contain '..': {dest!r}"
            )
        tail_parts.append(part)
        if probe.parent == probe:
            break
        probe = probe.parent

    if ".." in dest.parts[len(probe.parts) :]:
        raise InvalidPathError(
            f"Destination non-existent tail cannot contain '..': {dest!r}"
        )
    if is_link_or_junction(probe) and not probe.is_dir():
        raise InvalidPathError(f"Destination ancestor is a broken symlink: {probe!r}")

    ancestor_resolved = probe.resolve()
    current = ancestor_resolved
    for part in reversed(tail_parts):
        if part in ("", ".", ".."):
            raise InvalidPathError(
                f"Invalid path segment {part!r} in destination tail: {dest!r}"
            )
        current = current / part
        if is_link_or_junction(current):
            raise InvalidPathError(
                f"Newly created parent directory is a symlink/junction: {current!r}"
            )
        current.mkdir(exist_ok=True)
        if is_link_or_junction(current) or not current.is_dir():
            raise InvalidPathError(
                f"Newly created parent directory is not a real directory: {current!r}"
            )

    return current / dest.name


class File:
    """Immutable facade for one versioned file inside a Commit."""

    def __init__(
        self,
        *,
        logical_path: str,
        entry: FileEntry,
        blob_store: BlobStore,
        cache: LocalCache | None = None,
        root_uri: str | None = None,
    ) -> None:
        self.logical_path = logical_path
        self.file_entry = entry
        self.blob_store = blob_store
        self.local_cache = cache
        self.backend_root_uri = root_uri

    @property
    def path(self) -> str:
        """Normalized POSIX logical path inside the commit."""
        return self.logical_path

    @property
    def name(self) -> str:
        """Basename component of logical path."""
        return PurePosixPath(self.logical_path).name

    @property
    def hash(self) -> str:
        """64-character lowercase SHA-256 hex digest."""
        return self.file_entry.hash

    @property
    def short_hash(self) -> str:
        """First 8 characters of SHA-256 hex digest."""
        return self.file_entry.hash[:8]

    @property
    def size(self) -> int:
        """Exact byte size of the file."""
        return self.file_entry.size

    @property
    def content_type(self) -> str | None:
        """Optional MIME type string."""
        return self.file_entry.content_type

    @property
    def metadata(self) -> Mapping[str, Any]:
        """Deeply frozen per-file metadata mapping."""
        return self.file_entry.metadata

    def read_bytes(self, *, max_bytes: int | None = None) -> bytes:
        """Read and verify the entire file into bytes."""
        if max_bytes is not None and (type(max_bytes) is not int or max_bytes < 1):
            raise ValueError("max_bytes must be an int >= 1 or None")
        if max_bytes is not None and self.size > max_bytes:
            raise PayloadTooLargeError(
                f"File {self.path!r} ({self.size} bytes) exceeds max_bytes ({max_bytes})"
            )

        if self.local_cache is not None and (
            self.local_cache.config.max_bytes is None
            or self.size <= self.local_cache.config.max_bytes
        ):
            with open_verified_blob(
                self.blob_store,
                self.hash,
                self.size,
                cache=self.local_cache,
                root_uri=self.backend_root_uri,
            ) as fh:
                return fh.read()

        return self.blob_store.read_verified_bytes(
            self.hash, self.size, max_bytes=max_bytes
        )

    def read_text(
        self,
        encoding: str = "utf-8",
        *,
        max_bytes: int | None = None,
    ) -> str:
        """Read and verify the file and decode as text."""
        return self.read_bytes(max_bytes=max_bytes).decode(encoding)

    def iter_chunks(
        self, *, chunk_size: int = DEFAULT_CHUNK_SIZE
    ) -> AbstractContextManager[Iterator[bytes]]:
        """Stream verified chunks directly from BlobStore (bypasses LocalCache)."""
        return self.blob_store.iter_verified_chunks(
            self.hash, self.size, chunk_size=chunk_size
        )

    @contextmanager
    def open(
        self,
        mode: Literal["rb", "r"] = "rb",
        *,
        encoding: str = "utf-8",
        verify: bool = True,
        buffer_size: int = DEFAULT_BUFFER_SIZE,
    ) -> Iterator[BinaryIO | TextIO]:
        """Open file for reading ('rb' or 'r'), verified by default."""
        if mode not in ("rb", "r"):
            raise ValueError(
                f"Unsupported File.open mode {mode!r}; expected 'rb' or 'r'"
            )

        if verify:
            cm = open_verified_blob(
                self.blob_store,
                self.hash,
                self.size,
                cache=self.local_cache,
                root_uri=self.backend_root_uri,
            )
        else:
            logger.warning(
                "Opening {!r} with verify=False (unverified remote range reads; "
                "bypasses LocalCache)",
                self.path,
            )
            cm = self.blob_store.open_unverified_reader(
                self.hash, self.size, buffer_size=buffer_size
            )

        with cm as raw_fh:
            if mode == "rb":
                yield raw_fh
            else:
                text_fh = io.TextIOWrapper(raw_fh, encoding=encoding)
                try:
                    yield text_fh
                finally:
                    text_fh.close()

    def download_to(
        self,
        dest_path: str | Path,
        *,
        overwrite: bool = False,
    ) -> Path:
        """Download and verify file to dest_path with unified symlink containment."""
        if type(overwrite) is not bool:
            raise ValueError("overwrite must be a bool")
        dest = Path(dest_path)
        expected_canonical = prepare_download_destination(dest, overwrite=overwrite)

        if self.local_cache is not None:
            if self.backend_root_uri is None:
                raise ValueError("root_uri is required when cache is configured")
            placed = False
            for attempt in range(2):
                try:
                    cached_path, _ = self.local_cache.get_or_fetch_blob(
                        self.blob_store,
                        self.backend_root_uri,
                        self.hash,
                        self.size,
                    )
                    copy_or_reflink(cached_path, dest, mode="auto", overwrite=overwrite)
                    placed = True
                    break
                except (
                    IntegrityError,
                    StorageError,
                    CachePermissionError,
                    InvalidPathError,
                    FileExistsError,
                ):
                    raise
                except FileNotFoundError:
                    if attempt == 0:
                        continue
                    logger.warning(
                        "Cached blob evicted during download_to for {!r}; "
                        "falling back to direct download",
                        self.path,
                    )
                    break
                except (CacheEntryTooLargeError, OSError) as exc:
                    logger.warning(
                        "Cache download_to fallback for {!r} ({}); downloading directly",
                        self.path,
                        type(exc).__name__,
                    )
                    break
            if not placed:
                self.blob_store.download_verified(
                    self.hash, self.size, dest, overwrite=overwrite
                )
        else:
            self.blob_store.download_verified(
                self.hash, self.size, dest, overwrite=overwrite
            )

        # Post-publish containment anchored on ancestor_resolved
        if is_link_or_junction(dest) or dest.resolve() != expected_canonical:
            try:
                if os.path.lexists(dest):
                    os.unlink(dest)
            except OSError:
                pass
            raise InvalidPathError(
                f"Published download escaped expected canonical path: {dest!r}"
            )
        return dest

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, File):
            return NotImplemented
        return (
            self.path == other.path
            and self.hash == other.hash
            and self.size == other.size
            and self.content_type == other.content_type
            and dumps_jcs(self.metadata) == dumps_jcs(other.metadata)
        )

    def __hash__(self) -> int:
        return hash((self.path, self.hash, self.size, self.content_type))

    def __repr__(self) -> str:
        return f"File(path={self.path!r}, hash={self.short_hash!r}, size={self.size})"


class Commit:
    """Immutable snapshot facade wrapping a verified CommitManifest."""

    def __init__(
        self,
        manifest: CommitManifest,
        blob_store: BlobStore,
        *,
        cache: LocalCache | None = None,
        root_uri: str | None = None,
    ) -> None:
        self.commit_manifest = manifest
        self.blob_store = blob_store
        self.local_cache = cache
        self.backend_root_uri = root_uri
        self.file_facades: Mapping[str, File] = MappingProxyType(
            {
                path: File(
                    logical_path=path,
                    entry=entry,
                    blob_store=blob_store,
                    cache=cache,
                    root_uri=root_uri,
                )
                for path, entry in sorted(manifest.files.items())
            }
        )

    @classmethod
    def from_manifest(
        cls,
        manifest: CommitManifest,
        blob_store: BlobStore,
        *,
        cache: LocalCache | None = None,
        root_uri: str | None = None,
    ) -> Commit:
        """Construct a Commit facade from a verified CommitManifest."""
        return cls(manifest, blob_store, cache=cache, root_uri=root_uri)

    @property
    def manifest(self) -> CommitManifest:
        """Underlying frozen CommitManifest."""
        return self.commit_manifest

    @property
    def hash(self) -> str:
        """64-character lowercase SHA-256 commit hash."""
        return self.commit_manifest.hash

    @property
    def short_hash(self) -> str:
        """First 8 characters of commit hash (display-only)."""
        return self.commit_manifest.hash[:8]

    @property
    def dataset_name(self) -> str:
        """Dataset name bound into this commit."""
        return self.commit_manifest.dataset_name

    @property
    def parent_hash(self) -> str | None:
        """Parent commit hash, or None for initial commit."""
        return self.commit_manifest.parent_hash

    @property
    def is_initial(self) -> bool:
        """Return True iff this commit has no parent."""
        return self.commit_manifest.parent_hash is None

    @property
    def message(self) -> str:
        """Commit message."""
        return self.commit_manifest.message

    @property
    def timestamp(self) -> datetime:
        """UTC commit timestamp."""
        return self.commit_manifest.timestamp

    @property
    def tags(self) -> tuple[str, ...]:
        """Tuple of unique commit tags."""
        return self.commit_manifest.tags

    @property
    def metadata(self) -> Mapping[str, Any]:
        """Deeply frozen commit metadata mapping."""
        return self.commit_manifest.metadata

    @property
    def files(self) -> Mapping[str, File]:
        """Sorted immutable mapping of logical path -> File."""
        return self.file_facades

    @property
    def file_count(self) -> int:
        """Number of files in this commit."""
        return len(self.file_facades)

    @property
    def total_size(self) -> int:
        """Total byte size of all files in this commit."""
        return sum(f.size for f in self.file_facades.values())

    def list_files(self) -> list[str]:
        """Return sorted list of normalized logical file paths."""
        return list(self.file_facades.keys())

    def has_file(self, path: str) -> bool:
        """Return True iff normalized path exists in this commit."""
        return self.get_file(path) is not None

    def get_file(self, path: str) -> File | None:
        """Return File for normalized path, or None on missing/invalid path."""
        try:
            norm = normalize_logical_path(path)
        except (TypeError, InvalidPathError):
            return None
        return self.file_facades.get(norm)

    def require_file(self, path: str) -> File:
        """Normalize path and return File, or raise CommitFileNotFoundError."""
        norm = normalize_logical_path(path)
        fobj = self.file_facades.get(norm)
        if fobj is None:
            raise CommitFileNotFoundError(self.dataset_name, norm)
        return fobj

    def read_bytes(self, path: str, *, max_bytes: int | None = None) -> bytes:
        """Read and verify file bytes from this commit."""
        return self.require_file(path).read_bytes(max_bytes=max_bytes)

    def read_text(
        self,
        path: str,
        encoding: str = "utf-8",
        *,
        max_bytes: int | None = None,
    ) -> str:
        """Read and verify file text from this commit."""
        return self.require_file(path).read_text(encoding=encoding, max_bytes=max_bytes)

    def open_file(
        self,
        path: str,
        mode: Literal["rb", "r"] = "rb",
        *,
        encoding: str = "utf-8",
        verify: bool = True,
        buffer_size: int = DEFAULT_BUFFER_SIZE,
    ) -> AbstractContextManager[BinaryIO | TextIO]:
        """Open a file from this commit for reading."""
        return self.require_file(path).open(
            mode=mode,
            encoding=encoding,
            verify=verify,
            buffer_size=buffer_size,
        )

    def download_file(
        self,
        path: str,
        dest_path: str | Path,
        *,
        overwrite: bool = False,
    ) -> Path:
        """Download and verify a file from this commit to dest_path."""
        return self.require_file(path).download_to(dest_path, overwrite=overwrite)

    def materialize(
        self,
        dest_dir: str | Path,
        *,
        paths: Sequence[str] | None = None,
        link_mode: LinkMode = "auto",
        overwrite: bool = False,
    ) -> MaterializeReport:
        """Materialize all files (or subset) in this commit into dest_dir."""
        return materialize_commit(
            self.commit_manifest,
            self.blob_store,
            Path(dest_dir),
            cache=self.local_cache,
            root_uri=self.backend_root_uri,
            paths=paths,
            link_mode=link_mode,
            overwrite=overwrite,
        )

    def local_files(self, *, link_mode: ViewLinkMode = "auto") -> LocalFileView:
        """Return lazy read-only LocalFileView context manager for this commit."""
        return LocalFileView(
            self.commit_manifest,
            self.blob_store,
            cache=self.local_cache,
            root_uri=self.backend_root_uri,
            link_mode=link_mode,
        )

    def diff(self, other: Commit) -> CommitDiff:
        """Compute pure zero-I/O diff from self (older) to other (newer)."""
        return diff_commits(self.commit_manifest, other.commit_manifest)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Commit):
            return NotImplemented
        return self.dataset_name == other.dataset_name and self.hash == other.hash

    def __hash__(self) -> int:
        return hash((self.dataset_name, self.hash))

    def __repr__(self) -> str:
        msg = self.message
        preview = msg[:57] + "..." if len(msg) > 60 else msg
        return (
            f"Commit(hash={self.short_hash!r}, dataset={self.dataset_name!r}, "
            f"files={self.file_count}, message={preview!r})"
        )
