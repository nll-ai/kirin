"""Engine-layer frozen dataclasses and sentinels.

@spec ENG-BLOB-012, ENG-CMT-027, ENG-CMT-044, ENG-GC-030
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, BinaryIO, Literal

from kirin.storage.manifests import CommitManifest, FileEntry, HeadManifest


class UnsetType:
    """Sentinel type indicating an omitted optional parameter."""

    def __repr__(self) -> str:
        return "UNSET"


UNSET = UnsetType()


@dataclass(frozen=True)
class FileAddition:
    """Input descriptor for adding or replacing one file inside a commit."""

    logical_path: str
    source: Path | bytes | BinaryIO
    content_type: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))


@dataclass(frozen=True)
class BlobRef:
    """Result of storing a single blob via BlobStore.put_blob."""

    hash: str
    size: int
    deduplicated: bool


@dataclass(frozen=True)
class CommitResult:
    """Result returned by CommitEngine.commit."""

    manifest: CommitManifest
    head: HeadManifest
    skipped: bool
    uploaded_blobs: int
    deduplicated_blobs: int


@dataclass(frozen=True)
class CommitDiff:
    """Pure, sorted diff between two CommitManifest snapshots."""

    older_hash: str
    newer_hash: str
    added_files: Mapping[str, FileEntry]
    removed_files: Mapping[str, FileEntry]
    modified_files: Mapping[str, tuple[FileEntry, FileEntry]]
    unchanged_files: tuple[str, ...]
    added_tags: tuple[str, ...]
    removed_tags: tuple[str, ...]
    metadata_added: Mapping[str, Any]
    metadata_removed: Mapping[str, Any]
    metadata_changed: Mapping[str, tuple[Any, Any]]


@dataclass(frozen=True)
class GCReport:
    """Summary returned by GarbageCollector.collect."""

    dry_run: bool
    reference_time: datetime
    clock_source: Literal["backend_probe", "local_clock_fallback"]
    cutoff_time: datetime
    scanned_datasets: int
    scanned_commits: int
    scanned_blobs: int
    live_blobs: int
    orphan_blobs: tuple[str, ...]
    skipped_grace_blobs: tuple[str, ...]
    orphan_commits: tuple[str, ...]
    reclaimable_bytes: int
