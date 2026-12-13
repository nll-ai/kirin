"""Cache-layer configuration and report dataclasses.

@spec CACHE-STOR-002, CACHE-STOR-003, CACHE-EVCT-020, CACHE-MAT-013
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypeAlias

from kirin.storage.manifests import COMMIT_MAX_BYTES

DEFAULT_CACHE_MAX_BYTES: int = 10 * 1024 * 1024 * 1024  # 10 GiB
EVICT_LOW_WATERMARK_RATIO: float = 0.9
EVICT_TRIGGER_WRITE_RATIO: float = 0.05
EVICT_MIN_INTERVAL_SECONDS: float = 60.0
STALE_TEMP_AGE_SECONDS: float = 3600.0

CacheNamespace: TypeAlias = Literal["per_catalog", "shared"]
VerifyOnHit: TypeAlias = Literal["sha256", "size"]
LinkMode: TypeAlias = Literal["auto", "copy", "reflink", "hardlink"]
ViewLinkMode: TypeAlias = Literal["auto", "copy", "reflink"]


@dataclass(frozen=True)
class CacheConfig:
    """Configuration for LocalCache."""

    cache_dir: Path | None = None
    max_bytes: int | None = DEFAULT_CACHE_MAX_BYTES
    namespace: CacheNamespace = "per_catalog"
    verify_on_hit: VerifyOnHit = "sha256"
    max_manifest_bytes: int = COMMIT_MAX_BYTES

    def __post_init__(self) -> None:
        if self.max_bytes is not None and (
            type(self.max_bytes) is not int or self.max_bytes < 1
        ):
            raise ValueError("max_bytes must be an int >= 1 or None")
        if self.namespace not in ("per_catalog", "shared"):
            raise ValueError(
                f"namespace must be 'per_catalog' or 'shared', got {self.namespace!r}"
            )
        if self.verify_on_hit not in ("sha256", "size"):
            raise ValueError(
                f"verify_on_hit must be 'sha256' or 'size', got {self.verify_on_hit!r}"
            )
        if type(self.max_manifest_bytes) is not int or self.max_manifest_bytes < 1:
            raise ValueError("max_manifest_bytes must be an int >= 1")


@dataclass(frozen=True)
class CacheStats:
    """Point-in-time read-only statistics for LocalCache."""

    cache_dir: Path
    total_bytes: int
    blob_count: int
    commit_count: int
    catalog_count: int
    max_bytes: int | None


@dataclass(frozen=True)
class EvictionReport:
    """Summary returned by LocalCache.evict() and LocalCache.clear()."""

    evicted_blobs: int
    evicted_commits: int
    cleaned_temp_files: int
    freed_bytes: int
    remaining_bytes: int
    skipped_busy: bool


@dataclass(frozen=True)
class MaterializeReport:
    """Summary returned by materialize_commit()."""

    dest_dir: Path
    commit_hash: str
    files: Mapping[str, Path]
    cache_hits: int
    cache_misses: int
    total_bytes: int
