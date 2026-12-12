# Cache Eviction - EARS

**Parent LLD**: ./LLD.md

## Amortized Auto-Eviction & Locking

- [ ] **CACHE-EVCT-001**: When `LocalCache.get_or_fetch_blob` or `put_commit`
  completes a cache write while `config.max_bytes is not None` and
  `bytes_written_since_evict >= max(1, int(config.max_bytes * 0.05))`, the
  system shall invoke `evict()` automatically.
- [ ] **CACHE-EVCT-002**: When `LocalCache.get_or_fetch_blob` or `put_commit`
  completes a cache write while `config.max_bytes is not None` and at least
  `60.0` seconds have elapsed since `last_evict_monotonic`, the system shall
  invoke `evict()` automatically.
- [ ] **CACHE-EVCT-003**: When `LocalCache.evict()` is called directly, the
  system shall execute immediately without waiting for byte-count or
  time-interval trigger thresholds.
- [ ] **CACHE-EVCT-004**: When `LocalCache.evict()` runs, the system shall
  acquire an in-process per-`cache_dir` `threading.Lock` (with a POSIX
  `os.register_at_fork(after_in_child=...)` re-init hook) and a non-blocking
  exclusive OS lock on `<cache_root>/.evict.lock` (`O_CREAT | O_RDWR |
  O_NOFOLLOW`, mode `0o600`).
- [ ] **CACHE-EVCT-005**: If another process already holds
  `<cache_root>/.evict.lock` when `LocalCache.evict()` runs, then the system
  shall return `EvictionReport(..., skipped_busy=True)` immediately without
  blocking.

## Sweep Semantics & Protection Rules

- [ ] **CACHE-EVCT-010**: When `LocalCache.evict()` sweeps `catalogs/` and
  `shared-blobs/`, the system shall never follow symlinks or Windows junctions
  and shall unlink `.kirin-tmp-*` files older than `3600.0` seconds that are
  not registered in the current process's active-temps set.
- [ ] **CACHE-EVCT-011**: While `config.max_bytes is not None` and total cached
  bytes exceed `config.max_bytes`, the system shall delete cached blobs and
  commits in ascending `st_mtime` order until remaining bytes are
  `<= int(config.max_bytes * 0.9)`, skipping any path in `protected_paths` and
  skipping files raising `FileNotFoundError` or `PermissionError`.
- [ ] **CACHE-EVCT-012**: While `config.max_bytes is None`, the system shall
  clean up stale `.kirin-tmp-*` files older than `3600.0` seconds during
  `LocalCache.evict()` and evict zero cached blobs or commits.

## Inspection & Cache Clearing (`stats` / `clear`)

- [ ] **CACHE-EVCT-020**: When `LocalCache.stats()` is called, the system shall
  perform a read-only walk without blocking on `.evict.lock`, ignore
  `.evict.lock`, `.kirin-tmp-*`, and concurrent `FileNotFoundError`, count only
  valid 32-hex catalog directories under `catalogs/`, and return `CacheStats`
  with accurate `total_bytes`, `blob_count`, `commit_count`, `catalog_count`,
  `cache_dir`, and `max_bytes`.
- [ ] **CACHE-EVCT-021**: When `LocalCache.clear(root_uri=None)` is called, the
  system shall acquire `.evict.lock` (blocking up to `30.0` seconds, raising
  `CacheError` on timeout), remove all cached blobs and commits across
  `catalogs/` and `shared-blobs/` while preserving `<cache_root>` and
  `.evict.lock`, and return `EvictionReport(..., remaining_bytes=0,
  skipped_busy=False)`.
- [ ] **CACHE-EVCT-022**: When `LocalCache.clear(root_uri=<uri>)` is called
  with a specific `root_uri`, the system shall remove only
  `<cache_root>/catalogs/<sha256(root_uri)[:32]>/`, leave `shared-blobs/` and
  other catalog namespaces intact, and return `EvictionReport(...,
  skipped_busy=False)` with `remaining_bytes` equal to remaining cached bytes.

## Related Documents

- [Local Cache & File Materialization LLD](./LLD.md)
- [High-Level Design](../../high-level-design.md)
