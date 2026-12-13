# Cache Storage - EARS

**Parent LLD**: ./LLD.md

## Configuration, Default Policy & Root Hardening

- [x] **CACHE-STOR-001**: When `default_cache_enabled(root_uri)` is called, the
  system shall return `False` for `file://` and `memory://` roots and `True`
  for all other non-local, non-memory roots (remote cloud schemes and injected
  `obstore.store.HTTPStore` backends, noting `http://`/`https://` are never
  accepted through default string URI routing per HLD Decision 7).
- [x] **CACHE-STOR-002**: When `CacheConfig` is constructed, the system shall
  default `cache_dir=None`, `max_bytes=DEFAULT_CACHE_MAX_BYTES` (`10 *
  1024**3`), `namespace="per_catalog"`, `verify_on_hit="sha256"`, and
  `max_manifest_bytes=COMMIT_MAX_BYTES`.
- [x] **CACHE-STOR-003**: If `CacheConfig` receives invalid `max_bytes` (not
  `None` and not `type(v) is int and v >= 1`), invalid `namespace` (not in
  `("per_catalog", "shared")`), invalid `verify_on_hit` (not in `("sha256",
  "size")`), or invalid `max_manifest_bytes` (not `type(v) is int and v >= 1`),
  then the system shall raise `ValueError`.
- [x] **CACHE-STOR-004**: When `resolve_default_cache_dir()` resolves the cache
  root, the system shall expand `~` on `KIRIN_CACHE_DIR` when set and
  non-empty, and otherwise expand `~` on the OS-standard per-user cache base
  (`~/Library/Caches/kirin` on macOS, `%LOCALAPPDATA%\kirin\cache` falling back
  to `~/AppData/Local/kirin/cache` on Windows,
  `${XDG_CACHE_HOME:-~/.cache}/kirin` on Linux/POSIX).
- [x] **CACHE-STOR-005**: If an environment-derived base path in
  `resolve_default_cache_dir()` (`KIRIN_CACHE_DIR`, `XDG_CACHE_HOME`, or
  `LOCALAPPDATA`) is not an absolute path after `expanduser()`, then the system
  shall raise `CacheError`.
- [x] **CACHE-STOR-006**: When `verify_cache_root(cache_dir)` runs during
  `LocalCache.__init__`, the system shall resolve ancestor symlinks above
  `cache_dir` via `cache_dir.parent.resolve() / cache_dir.name`, create
  `<cache_root>` with mode `0o700` if absent (applying `os.chmod(..., 0o700)`),
  and return the canonical `Path`.
- [x] **CACHE-STOR-007**: If `verify_cache_root(cache_dir)` detects a symlink
  or Windows junction at `cache_dir`, a non-directory path, or (on POSIX)
  `st_uid != os.getuid()` or `(st_mode & 0o077) != 0`, then the system shall
  raise `CachePermissionError`.
- [x] **CACHE-STOR-008**: The system shall namespace commit manifests under
  `<cache_root>/catalogs/<sha256(root_uri)[:32]>/commits/<dataset_name>/`,
  blobs under `<cache_root>/catalogs/<sha256(root_uri)[:32]>/blobs/<h[:2]>/<h[2:]>`
  when `namespace="per_catalog"`, and blobs under
  `<cache_root>/shared-blobs/<h[:2]>/<h[2:]>` when `namespace="shared"`.
- [x] **CACHE-STOR-009**: The system shall not invalidate or revalidate a
  verified cached blob or commit manifest based on age or TTL.

## Write-Path Containment, Concurrency & Commit Caching (`CommitCache`)

- [x] **CACHE-STOR-010**: The system shall walk target path components from
  `<cache_root>` downward on every cache write (`put_commit` and
  `get_or_fetch_blob`), creating internal subdirectories with mode `0o700` and
  raising `CachePermissionError` (logged and skipped inside `put_commit`) if
  any component is a symlink or Windows junction.
- [x] **CACHE-STOR-011**: When two processes or threads concurrently fill the
  same blob or commit in `LocalCache`, the system shall write into distinct
  sibling `.kirin-tmp-<uuid4_hex>` temp files (`0o600`, `O_CREAT | O_EXCL |
  O_WRONLY | O_NOFOLLOW` on POSIX; `CreateFileW` with
  `FILE_FLAG_OPEN_REPARSE_POINT` on Windows) and converge atomically via
  `os.replace`, leaving a verified file.
- [x] **CACHE-STOR-012**: When `LocalCache.get_commit(root_uri, dataset_name,
  commit_hash)` runs, the system shall validate `dataset_name` and
  `commit_hash`, walk target path components rejecting symlinks/junctions
  (logging a warning and returning `None`), return `None` if absent, open
  without following symlinks/reparse points, verify `S_ISREG` and `st_size <=
  config.max_manifest_bytes`, verify via `parse_commit_manifest(raw,
  dataset_name=dataset_name, expected_hash=commit_hash)`, touch LRU mtime via
  `os.utime(fh.fileno(), None)` on POSIX (`os.utime(target_path, None)` on
  Windows, wrapped in `except OSError: pass`), and return the deeply frozen
  `CommitManifest`.
- [x] **CACHE-STOR-013**: If `LocalCache.get_commit` encounters a cached commit
  file that is non-regular, exceeds `config.max_manifest_bytes`, or raises
  `CorruptManifestError`, `UnsupportedFormatError`, or `IntegrityError`, then
  the system shall log a `loguru` warning, unlink the corrupt file (`except
  OSError: pass`), and return `None`.
- [x] **CACHE-STOR-014**: If `LocalCache.get_commit` or `put_commit` encounters
  any cache-local `CacheError` or `OSError` after initialization, then the
  system shall log a `loguru` warning and return `None` or skip writing without
  failing the caller.
- [x] **CACHE-STOR-015**: When `LocalCache.put_commit` stores a commit
  manifest whose `len(raw_bytes)` is within both `config.max_manifest_bytes`
  and `config.max_bytes` (when set), the system shall register its sibling
  `0o600` `.kirin-tmp-<uuid4_hex>` file in the in-process active-temps set,
  publish atomically via `os.replace`, unlink and unregister in `finally` on
  error, and trigger `maybe_evict(protected_paths=(target_path,))` best-effort
  (swallowing eviction errors with `logger.warning`).
- [x] **CACHE-STOR-016**: If `LocalCache.put_commit` receives `raw_bytes`
  exceeding `config.max_manifest_bytes` or exceeding `config.max_bytes` (when
  set), then the system shall log at debug level and skip writing to the cache.

## Blob Caching & Verified Seekable Handles

- [x] **CACHE-STOR-020**: When `LocalCache.get_blob_path` or
  `get_or_fetch_blob` is called, the system shall validate `expected_hash` via
  `validate_sha256` and `type(expected_size) is int and expected_size >= 0`
  (`ValueError` otherwise).
- [x] **CACHE-STOR-021**: When `LocalCache.get_blob_path` checks an existing
  cached blob, the system shall walk components from `<cache_root>` to the
  target rejecting symlinks/junctions (`CachePermissionError`), open without
  following symlinks/reparse points, verify `S_ISREG` and `st_size ==
  expected_size`, verify `hashlib.file_digest(fh, "sha256").hexdigest() ==
  expected_hash` when `config.verify_on_hit == "sha256"`, touch LRU mtime on
  the open fd (`except OSError: pass`), and return the path on hit.
- [x] **CACHE-STOR-022**: If `LocalCache.get_blob_path` detects a size mismatch
  or SHA-256 mismatch on an existing cached blob, then the system shall log an
  `{!r}`-escaped warning, unlink the corrupt file (`except OSError: pass`),
  and return `None`.
- [x] **CACHE-STOR-023**: If `LocalCache.get_or_fetch_blob` misses the cache
  and `config.max_bytes is not None` and `expected_size > config.max_bytes`,
  then the system shall raise `CacheEntryTooLargeError`.
- [x] **CACHE-STOR-024**: When `LocalCache.get_or_fetch_blob` misses the cache
  for a blob within `config.max_bytes`, the system shall stream from
  `blob_store.iter_verified_chunks(expected_hash, expected_size)` into a
  sibling `0o600` `.kirin-tmp-<uuid4_hex>` temp file (registered in the
  in-process active-temps set, refreshing temp `mtime` at least every `60.0`
  seconds during long transfers), publish atomically via `os.replace`, unlink
  and unregister in `finally` on error, trigger `maybe_evict` best-effort
  (swallowing eviction errors with `logger.warning`), and return
  `(target_path, False)`.
- [x] **CACHE-STOR-025**: If `open_verified_blob` is called with `cache is not
  None` and `root_uri is None`, then the system shall raise `ValueError`.
- [x] **CACHE-STOR-026**: When `open_verified_blob` acquires a handle with
  `cache` enabled, the system shall obtain and open the cached read-only handle
  outside the final `yield`, verify `S_ISREG` and `st_size == expected_size` on
  the opened cached handle, re-raise `(IntegrityError, StorageError,
  CachePermissionError)` before any retry or fallback, retry once on
  non-`StorageError` `FileNotFoundError`, and yield `fh` once with guaranteed
  `fh.close()` in `finally`.
- [x] **CACHE-STOR-027**: If `open_verified_blob` is called with `cache=None`
  or encounters `CacheEntryTooLargeError`, a second non-`StorageError`
  `FileNotFoundError`, or a cache-local `OSError`, then the system shall stream
  via `blob_store.iter_verified_chunks` into a private `0o600`
  `tempfile.TemporaryFile()`, seek to `0`, and yield that handle with
  guaranteed `fh.close()` in `finally`.

## Related Documents

- [Local Cache & File Materialization LLD](./LLD.md)
- [High-Level Design](../../high-level-design.md)
