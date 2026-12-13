"""Pure-Python storage value objects and transfer constants.

@spec STOR-OPS-005
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

DEFAULT_CHUNK_SIZE: int = 5 * 1024 * 1024  # 5 MiB (S3 multipart minimum)
MAX_CHUNK_SIZE: int = 256 * 1024 * 1024  # 256 MiB upper bound
DEFAULT_BUFFER_SIZE: int = 1024 * 1024  # 1 MiB reader buffer


@dataclass(frozen=True)
class ObjectVersion:
    """Opaque concurrency token for compare-and-swap storage updates."""

    e_tag: str | None = None
    version: str | None = None

    def __post_init__(self) -> None:
        if self.e_tag is not None and (type(self.e_tag) is not str or self.e_tag == ""):
            raise ValueError("ObjectVersion.e_tag must be a non-empty string or None")
        if self.version is not None and (
            type(self.version) is not str or self.version == ""
        ):
            raise ValueError("ObjectVersion.version must be a non-empty string or None")


@dataclass(frozen=True)
class ObjectInfo:
    """Metadata describing a single object stored in a StorageBackend."""

    path: str
    size: int
    last_modified: datetime
    version: ObjectVersion


@dataclass(frozen=True)
class GetResponse:
    """Bounded object bytes paired with its metadata at read time."""

    data: bytes
    info: ObjectInfo


@dataclass(frozen=True)
class ListDelimiterResult:
    """Immediate objects and child directory prefixes returned by delimiter listing."""

    common_prefixes: tuple[str, ...]
    objects: tuple[ObjectInfo, ...]
