"""Local caching and safe file materialization layer."""

from __future__ import annotations

from kirin.cache.materialize import (
    LocalFileView,
    MaterializationSymlinkGuard,
    copy_or_reflink,
    materialize_commit,
)
from kirin.cache.store import (
    LocalCache,
    default_cache_enabled,
    open_verified_blob,
    resolve_default_cache_dir,
    verify_cache_root,
)
from kirin.cache.types import (
    DEFAULT_CACHE_MAX_BYTES,
    EVICT_LOW_WATERMARK_RATIO,
    EVICT_MIN_INTERVAL_SECONDS,
    EVICT_TRIGGER_WRITE_RATIO,
    STALE_TEMP_AGE_SECONDS,
    CacheConfig,
    CacheNamespace,
    CacheStats,
    EvictionReport,
    LinkMode,
    MaterializeReport,
    VerifyOnHit,
    ViewLinkMode,
)

__all__ = [
    "DEFAULT_CACHE_MAX_BYTES",
    "EVICT_LOW_WATERMARK_RATIO",
    "EVICT_MIN_INTERVAL_SECONDS",
    "EVICT_TRIGGER_WRITE_RATIO",
    "STALE_TEMP_AGE_SECONDS",
    "CacheConfig",
    "CacheNamespace",
    "CacheStats",
    "EvictionReport",
    "LinkMode",
    "LocalCache",
    "LocalFileView",
    "MaterializationSymlinkGuard",
    "MaterializeReport",
    "VerifyOnHit",
    "ViewLinkMode",
    "copy_or_reflink",
    "default_cache_enabled",
    "materialize_commit",
    "open_verified_blob",
    "resolve_default_cache_dir",
    "verify_cache_root",
]
