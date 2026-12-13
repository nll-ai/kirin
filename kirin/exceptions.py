"""Unified exception hierarchy for Kirin.

@spec STOR-OPS-023, STOR-OPS-030, STOR-OPS-057, STOR-OPS-058, ENG-CMT-045
"""

from __future__ import annotations


class KirinError(Exception):
    """Base exception for all Kirin errors.

    Overrides ``__str__`` so subclasses that also inherit from ``KeyError`` render
    their plain message without extra single-quote wrapping.
    """

    def __init__(self, message: str = "") -> None:
        super().__init__(message)
        self.message = message

    def __str__(self) -> str:
        return self.message


# --- Storage-layer exceptions ---


class StorageError(KirinError):
    """Base exception for storage backend failures."""


class ObjectNotFoundError(StorageError, FileNotFoundError):
    """Raised when a storage object does not exist at the requested key."""


class ObjectAlreadyExistsError(StorageError, FileExistsError):
    """Raised when ``put_if_absent`` targets a key that already exists."""


class PreconditionFailedError(StorageError):
    """Raised when ``put_if_match`` fails due to a missing key or version mismatch."""


class PayloadTooLargeError(StorageError):
    """Raised when an object or manifest exceeds its configured byte limit."""


class StorageAuthError(StorageError):
    """Raised on authentication or permission failures against storage."""


class StorageConfigError(StorageError, ValueError):
    """Raised on invalid storage URIs, schemes, credentials-in-URI, or options."""


class StorageNotSupportedError(StorageError):
    """Raised when a backend cannot guarantee required CAS or storage operations."""


class InvalidPathError(KirinError, ValueError):
    """Raised on invalid storage keys, prefixes, dataset names, or symlink escapes."""


class UnsupportedFormatError(KirinError):
    """Raised when a valid JSON manifest declares an unsupported format_version."""


class CorruptManifestError(KirinError):
    """Raised on malformed JSON, schema violations, cycles, or broken invariants."""


class IntegrityError(KirinError):
    """Raised on SHA-256 mismatch, byte-length mismatch, or Pass-2 upload mutation."""


# --- Engine-layer domain exceptions ---


class ConcurrentCommitError(KirinError):
    """Raised when a head swap or dataset mutation collides with another writer."""

    def __init__(
        self,
        dataset_name: str,
        *,
        expected_parent: str | None = None,
        message: str | None = None,
    ) -> None:
        self.dataset_name = dataset_name
        self.expected_parent = expected_parent
        text = message or (
            f"Concurrent modification detected for dataset {dataset_name!r} "
            f"(expected parent: {expected_parent!r}); call dataset.refresh() to "
            "load the new head before retrying"
        )
        super().__init__(text)


class CommitNotFoundError(KirinError, KeyError):
    """Raised when a commit hash or prefix matches zero commits."""

    def __init__(
        self,
        dataset_name: str,
        commit_ref: str,
        *,
        message: str | None = None,
    ) -> None:
        self.dataset_name = dataset_name
        self.commit_ref = commit_ref
        text = message or (
            f"Commit {commit_ref!r} not found in dataset {dataset_name!r}"
        )
        super().__init__(text)


class AmbiguousCommitError(KirinError, ValueError):
    """Raised when a short commit prefix matches two or more reachable commits."""

    def __init__(
        self,
        prefix: str,
        matches: tuple[str, ...],
        *,
        message: str | None = None,
    ) -> None:
        self.prefix = prefix
        self.matches = tuple(matches)
        text = message or (
            f"Commit prefix {prefix!r} is ambiguous; matched {len(self.matches)} commits"
        )
        super().__init__(text)


class DatasetNotFoundError(KirinError, KeyError):
    """Raised when a dataset's head.json does not exist."""

    def __init__(self, dataset_name: str, *, message: str | None = None) -> None:
        self.dataset_name = dataset_name
        text = message or f"Dataset {dataset_name!r} not found"
        super().__init__(text)


class DatasetAlreadyExistsError(KirinError, FileExistsError):
    """Raised by ``create_dataset(exist_ok=False)`` when the dataset already exists."""

    def __init__(self, dataset_name: str, *, message: str | None = None) -> None:
        self.dataset_name = dataset_name
        text = message or f"Dataset {dataset_name!r} already exists"
        super().__init__(text)


class EmptyCommitError(KirinError, ValueError):
    """Raised when ``commit()`` is called with neither additions nor removals."""


class CommitFileNotFoundError(KirinError, FileNotFoundError):
    """Raised when a logical file path is absent from a commit."""

    def __init__(
        self,
        dataset_name: str,
        logical_path: str,
        *,
        message: str | None = None,
    ) -> None:
        self.dataset_name = dataset_name
        self.logical_path = logical_path
        text = message or (
            f"File {logical_path!r} not found in dataset {dataset_name!r}"
        )
        super().__init__(text)


class DetachedHeadError(KirinError):
    """Raised when a mutation is attempted while a Dataset is in detached mode."""

    def __init__(
        self,
        dataset_name: str,
        current_commit: str,
        *,
        message: str | None = None,
    ) -> None:
        self.dataset_name = dataset_name
        self.current_commit = current_commit
        text = message or (
            f"Dataset {dataset_name!r} is detached at {current_commit[:8]!r}; "
            "call checkout() to re-attach to HEAD before mutating"
        )
        super().__init__(text)


# --- Cache-layer exceptions ---


class CacheError(KirinError):
    """Base exception for local cache errors."""


class CachePermissionError(CacheError):
    """Raised on insecure cache directory ownership, mode, or symlink/junction."""


class CacheEntryTooLargeError(CacheError):
    """Raised when a blob exceeds the configured cache ``max_bytes`` budget."""


__all__ = [
    "AmbiguousCommitError",
    "CacheEntryTooLargeError",
    "CacheError",
    "CachePermissionError",
    "CommitFileNotFoundError",
    "CommitNotFoundError",
    "ConcurrentCommitError",
    "CorruptManifestError",
    "DatasetAlreadyExistsError",
    "DatasetNotFoundError",
    "DetachedHeadError",
    "EmptyCommitError",
    "IntegrityError",
    "InvalidPathError",
    "KirinError",
    "ObjectAlreadyExistsError",
    "ObjectNotFoundError",
    "PayloadTooLargeError",
    "PreconditionFailedError",
    "StorageAuthError",
    "StorageConfigError",
    "StorageError",
    "StorageNotSupportedError",
    "UnsupportedFormatError",
]
