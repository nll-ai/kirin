"""Pure-Python StorageBackend protocol (zero obstore imports).

@spec STOR-OPS-001, STOR-OPS-002, STOR-OPS-003
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence
from contextlib import AbstractContextManager
from typing import BinaryIO, Protocol, runtime_checkable

from kirin.storage.types import (
    DEFAULT_BUFFER_SIZE,
    DEFAULT_CHUNK_SIZE,
    GetResponse,
    ListDelimiterResult,
    ObjectInfo,
    ObjectVersion,
)


@runtime_checkable
class StorageBackend(Protocol):
    """Backend-agnostic byte-storage protocol with atomic conditional writes."""

    @property
    def root_uri(self) -> str:
        """Sanitized, canonical string identifier for this backend root."""
        ...

    def head(self, key: str) -> ObjectInfo:
        """Return metadata for key. Raises ObjectNotFoundError if absent."""
        ...

    def exists(self, key: str) -> bool:
        """Return True if key exists, False if absent."""
        ...

    def get_bytes(
        self,
        key: str,
        *,
        max_bytes: int | None = None,
    ) -> GetResponse:
        """Read entire object and its metadata (for bounded manifests/heads)."""
        ...

    def get_stream(
        self,
        key: str,
        *,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
    ) -> AbstractContextManager[Iterator[bytes]]:
        """Stream object bytes in chunks without loading whole object into RAM."""
        ...

    def open_reader(
        self,
        key: str,
        *,
        buffer_size: int = DEFAULT_BUFFER_SIZE,
        size: int | None = None,
    ) -> AbstractContextManager[BinaryIO]:
        """Return a seekable, read-only binary file-like object (unverified range reads)."""
        ...

    def put_if_absent(
        self,
        key: str,
        data: bytes | Iterable[bytes],
        *,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
    ) -> ObjectVersion:
        """Atomically create key only if it does not already exist."""
        ...

    def put_if_match(
        self,
        key: str,
        data: bytes,
        expected_version: ObjectVersion,
    ) -> ObjectVersion:
        """Atomically overwrite key only if its current version matches."""
        ...

    def delete(self, key: str, *, missing_ok: bool = True) -> None:
        """Delete a single object."""
        ...

    def delete_many(
        self,
        keys: Sequence[str],
        *,
        missing_ok: bool = True,
    ) -> None:
        """Delete multiple objects, using bulk APIs when supported."""
        ...

    def list_prefix(self, prefix: str = "") -> Iterator[ObjectInfo]:
        """Yield ObjectInfo for all objects under whole-segment prefix."""
        ...

    def list_with_delimiter(self, prefix: str = "") -> ListDelimiterResult:
        """List immediate objects and child prefixes under whole-segment prefix."""
        ...
