"""Core versioning engine: BlobStore, CommitEngine, GarbageCollector, and diffing."""

from __future__ import annotations

from kirin.engine.blobs import BlobStore
from kirin.engine.commits import CommitCache, CommitEngine, diff_commits
from kirin.engine.gc import GarbageCollector
from kirin.engine.types import (
    UNSET,
    BlobRef,
    CommitDiff,
    CommitResult,
    FileAddition,
    GCReport,
    UnsetType,
)

__all__ = [
    "UNSET",
    "BlobRef",
    "BlobStore",
    "CommitCache",
    "CommitDiff",
    "CommitEngine",
    "CommitResult",
    "FileAddition",
    "GCReport",
    "GarbageCollector",
    "UnsetType",
    "diff_commits",
]
