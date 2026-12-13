"""Kirin: linear, content-addressed file versioning for Python.

@spec API-QRY-022, API-QRY-023
"""

from __future__ import annotations

from kirin import query
from kirin.api.catalog import Catalog
from kirin.api.commit import Commit, File
from kirin.api.dataset import Dataset
from kirin.cache.materialize import LocalFileView
from kirin.cache.store import LocalCache
from kirin.cache.types import (
    CacheConfig,
    CacheStats,
    EvictionReport,
    LinkMode,
    MaterializeReport,
    ViewLinkMode,
)
from kirin.engine.types import (
    UNSET,
    CommitDiff,
    CommitResult,
    FileAddition,
    GCReport,
    UnsetType,
)
from kirin.exceptions import (
    AmbiguousCommitError,
    CacheEntryTooLargeError,
    CacheError,
    CachePermissionError,
    CommitFileNotFoundError,
    CommitNotFoundError,
    ConcurrentCommitError,
    CorruptManifestError,
    DatasetAlreadyExistsError,
    DatasetNotFoundError,
    DetachedHeadError,
    EmptyCommitError,
    IntegrityError,
    InvalidPathError,
    KirinError,
    ObjectAlreadyExistsError,
    ObjectNotFoundError,
    PayloadTooLargeError,
    PreconditionFailedError,
    StorageAuthError,
    StorageConfigError,
    StorageError,
    StorageNotSupportedError,
    UnsupportedFormatError,
)
from kirin.query import MetadataPredicate
from kirin.storage.backend import StorageBackend
from kirin.storage.diagnostics import verify_cas_support
from kirin.storage.manifests import CommitManifest, FileEntry, HeadManifest
from kirin.storage.types import (
    GetResponse,
    ListDelimiterResult,
    ObjectInfo,
    ObjectVersion,
)

__all__ = [
    "UNSET",
    "AmbiguousCommitError",
    "CacheConfig",
    "CacheEntryTooLargeError",
    "CacheError",
    "CachePermissionError",
    "CacheStats",
    "Catalog",
    "Commit",
    "CommitDiff",
    "CommitFileNotFoundError",
    "CommitManifest",
    "CommitNotFoundError",
    "CommitResult",
    "ConcurrentCommitError",
    "CorruptManifestError",
    "Dataset",
    "DatasetAlreadyExistsError",
    "DatasetNotFoundError",
    "DetachedHeadError",
    "EmptyCommitError",
    "EvictionReport",
    "File",
    "FileAddition",
    "FileEntry",
    "GCReport",
    "GetResponse",
    "HeadManifest",
    "IntegrityError",
    "InvalidPathError",
    "KirinError",
    "LinkMode",
    "ListDelimiterResult",
    "LocalCache",
    "LocalFileView",
    "MaterializeReport",
    "MetadataPredicate",
    "ObjectAlreadyExistsError",
    "ObjectInfo",
    "ObjectNotFoundError",
    "ObjectVersion",
    "PayloadTooLargeError",
    "PreconditionFailedError",
    "StorageAuthError",
    "StorageBackend",
    "StorageConfigError",
    "StorageError",
    "StorageNotSupportedError",
    "UnsetType",
    "UnsupportedFormatError",
    "ViewLinkMode",
    "query",
    "skill_path",
    "verify_cas_support",
]


def skill_path() -> str:
    """Return the path of the bundled agent ``SKILL.md`` for this package."""
    from kirin.skills import skill_path as _skill_path

    return _skill_path()
