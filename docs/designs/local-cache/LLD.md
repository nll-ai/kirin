# Local Cache & File Materialization - Low-Level Design

**Created**: 2026-12-11
**HLD Link**: ../../high-level-design.md

## Overview

This document specifies Kirin's local caching and file materialization layer
(`kirin.cache`):

- **`LocalCache`**: owner-private (`0o700`/`0o600`), verified content-addressed
  disk cache for immutable blobs and immutable commit manifests (implementing
  the `CommitCache` hook from the
  [Commit Engine LLD](../commit-engine/LLD.md)), with `per_catalog` isolation
  by default, full SHA-256 verification on both writes and default hits, and
  amortized bounded LRU eviction.
- **`open_verified_blob`**: unified verified seekable file-handle helper
  backing default `File.open()` reads (avoiding unverified remote range
  streaming).
- **`materialize_commit`**: symlink-safe checkout of an immutable
  `CommitManifest` (or subset of logical paths) into a local directory using
  staged copy-on-write reflinks (`clonefile` / `FICLONE`) with chunked-copy
  fallback.
- **`LocalFileView`**: read-only, lazy `collections.abc.Mapping[str, Path]`
  context manager backed by `LocalCache` via instant reflinks/copies (replacing
  the previous prototype's broken `LazyLocalFiles` wrapper without
  re-downloading on every run).

All modules in `kirin.cache` are pure Python, depend only on `kirin.storage`
and `kirin.engine`, never import `obstore`, and never cache mutable `head.json`
or dataset listings (tracked separately as a post-v1 enhancement in GitHub
issue #70).

## Context

Per the [High-Level Design](../../high-level-design.md),
[Storage Backend LLD](../storage-backend/LLD.md), and
[Commit Engine LLD](../commit-engine/LLD.md):

- Immutable blobs (`blobs/<h[:2]>/<h[2:]>`) and immutable commits
  (`commits/<hash>.json`) never change, so disk caching requires no TTL or
  invalidation once integrity is verified (HLD Decision 2 & Decision 4).
- Every cache write streams to a temporary file, verifies SHA-256 and byte
  length, and atomically renames into place; default cache hits verify SHA-256
  as well (with opt-in `"size"` mode for trusted workstations) so enabling the
  cache never downgrades read integrity below uncached `BlobStore` reads (HLD
  Decision 4).
- Default cache directories are per-user with POSIX mode `0o700` (files
  `0o600`), use `per_catalog` namespacing by default, and enforce symlink-safe
  containment during materialization (HLD Decision 4).
- `CommitCache.get_commit()` MUST verify every cached commit read from disk via
  `parse_commit_manifest(..., dataset_name=dataset_name,
  expected_hash=commit_hash)` and never fail a `CommitEngine` read/commit
  operation on cache-local errors (Commit Engine LLD).

## Component Architecture

```text
┌───────────────────────────────────────────────────────────────────┐
│  Callers: Public Python API (Catalog, Dataset, Commit, File)      │
└───────────────────────────────┬───────────────────────────────────┘
                                │
┌───────────────────────────────▼───────────────────────────────────┐
│  kirin.cache (pure Python — zero obstore imports)                 │
│  ┌────────────────┐ ┌─────────────────────┐ ┌───────────────────┐ │
│  │ types.py       │ │ store.py            │ │ materialize.py    │ │
│  │ - CacheConfig  │ │ - LocalCache        │ │ - materialize_    │ │
│  │ - CacheStats   │ │   (CommitCache)     │ │   commit()        │ │
│  │ - Eviction     │ │ - resolve_default_  │ │ - LocalFileView   │ │
│  │   Report       │ │   cache_dir()       │ │ - copy_or_reflink │ │
│  │ - Materialize  │ │ - verify_cache_root │ │ - Materialization │ │
│  │   Report       │ │ - default_cache_    │ │   SymlinkGuard    │ │
│  │                │ │   enabled()         │ │                   │ │
│  │                │ │ - open_verified_    │ │                   │ │
│  │                │ │   blob()            │ │                   │ │
│  └────────────────┘ └──────────┬──────────┘ └─────────┬─────────┘ │
└────────────────────────────────┼──────────────────────┼───────────┘
                                 │                      │
┌────────────────────────────────▼──────────────────────▼───────────┐
│  kirin.engine (BlobStore, CommitCache) & kirin.storage (manifests)│
└───────────────────────────────────────────────────────────────────┘
```

## On-Disk Cache Layout, Default Policy & Security

### Default Cache Policy (`default_cache_enabled`)

Used by the Public Python API (LLD 4) when callers do not pass an explicit
cache override:

```python
def default_cache_enabled(root_uri: str) -> bool:
    """Return False for file:// and memory:// roots; True for all other
    non-local, non-memory roots (remote cloud schemes and injected HTTPStore).
    """
```

- **Local (`file://`) and in-memory (`memory://`) roots**: caching disabled by
  default (avoids duplicating local files across volumes or persisting
  ephemeral in-memory test stores).
- **Remote object stores** (`s3://`, `s3a://`, `gs://`, `az://`, `azure://`,
  `abfs://`, `abfss://`, injected `HTTPStore`): caching enabled by default
  using `LocalCache(CacheConfig())`.
- Callers may always opt in or out explicitly regardless of backend scheme.

### Default Cache Directory Resolution (`resolve_default_cache_dir`)

```python
def resolve_default_cache_dir() -> Path:
    """Resolve and validate the OS-standard per-user default cache root.

    Raises CacheError if an env-var override resolves to a relative path.
    """
```

Resolution order when `CacheConfig.cache_dir` is `None`:

1. `KIRIN_CACHE_DIR` env var (if set and non-empty).
2. Otherwise OS-standard per-user cache location:
   - macOS (`sys.platform == "darwin"`): `Path.home() / "Library" / "Caches" / "kirin"`
   - Windows (`sys.platform == "win32"`):
     `Path(os.environ["LOCALAPPDATA"]) / "kirin" / "cache"` (falling back to
     `Path.home() / "AppData" / "Local" / "kirin" / "cache"`)
   - Linux / other POSIX:
     `Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")) / "kirin"`

Every environment-derived base (`KIRIN_CACHE_DIR`, `XDG_CACHE_HOME`, and
`LOCALAPPDATA`) is expanded with `expanduser()` and rejected with `CacheError`
if it is not an absolute path (`not path.is_absolute()`), preventing cwd-based
cache redirection. Trust assumption: the user's home / env-configured parent
directory is trusted and owned by the user (do not run privileged `root`
processes with untrusted `HOME` / `KIRIN_CACHE_DIR`).

### Cache Directory Structure

```text
<cache_root>/                               # POSIX mode 0o700 (owner only)
├── .evict.lock                             # POSIX mode 0o600 (non-blocking)
├── catalogs/
│   └── <catalog_id>/                       # sha256(root_uri)[:32]
│       ├── commits/
│       │   └── <dataset_name>/
│       │       └── <commit_hash>.json      # POSIX mode 0o600
│       └── blobs/                          # used when namespace="per_catalog"
│           └── <sha256[:2]>/
│               └── <sha256[2:]>            # POSIX mode 0o600 (0o400 if hardlinked)
└── shared-blobs/                           # used when namespace="shared"
    └── <sha256[:2]>/
        └── <sha256[2:]>                    # POSIX mode 0o600 (0o400 if hardlinked)
```

Namespace key derivation & trust boundary:

- Callers MUST pass `StorageBackend.root_uri` verbatim (already sanitized and
  trailing-slash normalized, with unique `memory://id-<uuid4_hex>` per isolated
  `MemoryStore`).
- `catalog_id = hashlib.sha256(root_uri.encode("utf-8")).hexdigest()[:32]`
  (128-bit prefix).
- **Default `namespace="per_catalog"`** provides URI-hygiene and deduplication
  separation between distinct catalog URIs. Note: it is **not** a
  cross-credential boundary for processes running under the same OS UID (which
  share filesystem access to `<cache_root>` and produce the same `catalog_id`
  for one URI accessed under different profiles). For strict cross-credential
  isolation, use separate OS users or separate `cache_dir` directories per
  security principal.
- **Opt-in `namespace="shared"`** stores blobs under `shared-blobs/` for
  cross-catalog deduplication on single-user workstations. Commit manifests are
  **always** namespaced under `catalogs/<catalog_id>/commits/<dataset_name>/`.

### Cache Root Security & Permission Enforcement (`verify_cache_root`)

```python
def verify_cache_root(cache_dir: Path) -> Path:
    """Create (if absent) and validate cache root ownership, mode, and symlink safety.

    Returns canonical Path to cache root. Raises CachePermissionError on
    symlink/junction, wrong UID, or non-private POSIX mode.
    """
```

Scope of checks:

- **At `LocalCache.__init__()`** (`verify_cache_root` — fail loud):
  1. Reject if `cache_dir` itself is a symlink or (on Windows) an NTFS junction
     (`os.path.islink(p)` or `os.path.isjunction(p)` -> `CachePermissionError`).
     Resolve ancestor OS symlinks *above* `cache_dir` (such as `/var ->
     /private/var` on macOS) via `cache_dir.parent.resolve() / cache_dir.name`.
  2. Create `<cache_root>` if absent (`os.makedirs(..., mode=0o700,
     exist_ok=True)`) and apply `os.chmod(cache_root, 0o700)` on creation.
  3. On POSIX, inspect `st = os.lstat(cache_root)`:
     - Must satisfy `stat.S_ISDIR(st.st_mode)` (`CachePermissionError`).
     - Must satisfy `st.st_uid == os.getuid()` (`CachePermissionError`).
     - Must satisfy `(st.st_mode & 0o077) == 0` (`CachePermissionError`).
  4. On Windows: per-user `%LOCALAPPDATA%` ACLs are the OS permission
     boundary; verify `cache_root` is a real directory and not a reparse point
     (`not os.path.islink(p) and not os.path.isjunction(p)`).
- **On each cache read/write** (O(depth) per target path — NOT a full-tree
  walk):
  - Walk only the path components from `<cache_root>` down to the target key,
    rejecting any symlink or Windows junction (`os.path.islink` /
    `os.path.isjunction` -> `CachePermissionError`).
  - Internal subdirectories are created with mode `0o700`.
  - Every temp file is created with `O_CREAT | O_EXCL | O_WRONLY | O_NOFOLLOW`
    at mode `0o600` on POSIX (and via Win32 `CreateFileW` with
    `FILE_FLAG_OPEN_REPARSE_POINT` on Windows) and published atomically via
    `os.replace()`.

## Data Models (`kirin.cache.types`)

Constants (defined in `kirin.cache.types`):

- `DEFAULT_CACHE_MAX_BYTES: int = 10 * 1024 * 1024 * 1024` (10 GiB)
- `EVICT_LOW_WATERMARK_RATIO: float = 0.9`
- `EVICT_TRIGGER_WRITE_RATIO: float = 0.05` (trigger eviction after 5% of
  `max_bytes` written)
- `EVICT_MIN_INTERVAL_SECONDS: float = 60.0`
- `STALE_TEMP_AGE_SECONDS: float = 3600.0` (1 hour)

All models are frozen dataclasses in `kirin.cache.types`:

### `CacheConfig`

| Field | Type | Default | Description |
| --- | --- | --- | --- |
| `cache_dir` | `Path \| None` | `None` | Root directory (`None` -> `resolve_default_cache_dir()`) |
| `max_bytes` | `int \| None` | `DEFAULT_CACHE_MAX_BYTES` | Maximum total cache size in bytes (`>= 1`, or `None` for unbounded) |
| `namespace` | `Literal["per_catalog", "shared"]` | `"per_catalog"` | Blob namespace separation mode |
| `verify_on_hit` | `Literal["sha256", "size"]` | `"sha256"` | Blob cache-hit verification mode (`"sha256"` default matches HLD verified-cache guarantee; `"size"` opt-in for trusted local disks; commits always verify full JCS SHA-256) |
| `max_manifest_bytes` | `int` | `COMMIT_MAX_BYTES` (64 MiB) | Maximum cached commit manifest byte size (enforced on both write and read) |

Validation in `CacheConfig.__post_init__`:

- `max_bytes is None or (type(max_bytes) is int and max_bytes >= 1)` (`ValueError`).
- `namespace in ("per_catalog", "shared")` (`ValueError`).
- `verify_on_hit in ("sha256", "size")` (`ValueError`).
- `type(max_manifest_bytes) is int and max_manifest_bytes >= 1` (`ValueError`).

### `CacheStats`

| Field | Type | Description |
| --- | --- | --- |
| `cache_dir` | `Path` | Resolved cache root path |
| `total_bytes` | `int` | Total bytes of cached blobs and commits (excludes `.evict.lock` and in-flight `.kirin-tmp-*`) |
| `blob_count` | `int` | Total cached blob files |
| `commit_count` | `int` | Total cached commit manifest files |
| `catalog_count` | `int` | Number of valid 32-hex catalog directories under `catalogs/` |
| `max_bytes` | `int \| None` | Configured upper bound |

### `EvictionReport`

| Field | Type | Description |
| --- | --- | --- |
| `evicted_blobs` | `int` | Number of cached blobs removed |
| `evicted_commits` | `int` | Number of cached commit manifests removed |
| `cleaned_temp_files` | `int` | Number of stale `.kirin-tmp-*` files removed |
| `freed_bytes` | `int` | Total bytes freed |
| `remaining_bytes` | `int` | Remaining cached bytes after sweep (`0` after full `clear(root_uri=None)`) |
| `skipped_busy` | `bool` | `True` if another process held `.evict.lock` during `evict()`; always `False` for `clear()` |

### `MaterializeReport`

| Field | Type | Description |
| --- | --- | --- |
| `dest_dir` | `Path` | Canonical destination root directory |
| `commit_hash` | `str` | Materialized commit SHA-256 hash |
| `files` | `Mapping[str, Path]` | Sorted immutable mapping (`MappingProxyType`) of normalized logical path -> materialized local `Path` |
| `cache_hits` | `int` | Files satisfied from `LocalCache` |
| `cache_misses` | `int` | Files fetched from `StorageBackend` (including direct fallbacks) |
| `total_bytes` | `int` | Sum of materialized file sizes in bytes |

## `LocalCache` Design (`kirin.cache.store`)

```python
class LocalCache:
    """Verified content-addressed local disk cache implementing CommitCache.

    Thread-safe and multi-process safe across all read, fill, evict, and clear
    methods (concurrent fills of the same blob/commit stream to distinct UUID
    temp files and converge atomically via os.replace).
    """

    def __init__(self, config: CacheConfig | None = None) -> None: ...

    @property
    def config(self) -> CacheConfig: ...

    @property
    def cache_dir(self) -> Path: ...

    # --- CommitCache protocol implementation ---
    def get_commit(
        self,
        root_uri: str,
        dataset_name: str,
        commit_hash: str,
    ) -> CommitManifest | None: ...

    def put_commit(
        self,
        root_uri: str,
        dataset_name: str,
        raw_bytes: bytes,
        manifest: CommitManifest,
    ) -> None: ...

    # --- Verified blob caching ---
    def get_blob_path(
        self,
        root_uri: str,
        expected_hash: str,
        expected_size: int,
    ) -> Path | None: ...

    def get_or_fetch_blob(
        self,
        blob_store: BlobStore,
        root_uri: str,
        expected_hash: str,
        expected_size: int,
    ) -> tuple[Path, bool]:
        """Return (cached_path, was_cache_hit).

        Raises CacheEntryTooLargeError if config.max_bytes is set and
        expected_size > config.max_bytes.
        Raises CachePermissionError if a symlink/junction is detected inside
        cache_root.
        Raises IntegrityError or StorageError on remote verification/I/O error.
        """
        ...

    def open_verified(
        self,
        blob_store: BlobStore,
        root_uri: str,
        expected_hash: str,
        expected_size: int,
    ) -> AbstractContextManager[BinaryIO]: ...

    # --- Maintenance & inspection ---
    def evict(
        self,
        *,
        protected_paths: Collection[Path] = (),
    ) -> EvictionReport: ...

    def stats(self) -> CacheStats: ...

    def clear(self, *, root_uri: str | None = None) -> EvictionReport: ...

def open_verified_blob(
    blob_store: BlobStore,
    expected_hash: str,
    expected_size: int,
    *,
    cache: LocalCache | None = None,
    root_uri: str | None = None,
) -> AbstractContextManager[BinaryIO]:
    """Unified entry point for verified seekable reads (cached or uncached).

    Raises ValueError if cache is not None and root_uri is None. Callers MUST
    pass StorageBackend.root_uri verbatim.
    """
```

### Commit Caching Behavior (`get_commit` / `put_commit`)

Consistent with the `CommitCache` protocol ("never fail a `CommitEngine` read
or commit operation"): `LocalCache.__init__()` fails loudly with
`CachePermissionError` on an insecure root, while `get_commit()` and
`put_commit()` swallow any subsequent cache-local `CacheError` or `OSError`
with `logger.warning` and return `None` / skip so `CommitEngine` falls back
cleanly to `StorageBackend`.

- **`get_commit(root_uri, dataset_name, commit_hash)`**:
  1. Validates `dataset_name` and `commit_hash` (`validate_dataset_name`,
     `validate_sha256`).
  2. Resolves `<cache_root>/catalogs/<catalog_id>/commits/<dataset_name>/<commit_hash>.json`
     and checks target components for symlinks/junctions.
  3. If file does not exist -> returns `None`.
  4. Opens without following symlinks (`os.O_RDONLY | os.O_NOFOLLOW` on POSIX;
     Win32 `FILE_FLAG_OPEN_REPARSE_POINT` on Windows) inside
     `with os.fdopen(...) as fh:`:
     - Checks `stat.S_ISREG(st.st_mode)` and `st.st_size <=
       self.config.max_manifest_bytes`. If non-regular or oversize: logs
       `logger.warning`, unlinks the file (`except OSError: pass`), and returns
       `None`.
     - Reads raw bytes and calls `parse_commit_manifest(raw,
       dataset_name=dataset_name, expected_hash=commit_hash)` (mandatory JCS
       SHA-256 verification).
     - On `CorruptManifestError`, `UnsupportedFormatError`, or
       `IntegrityError`: logs `logger.warning`, unlinks the corrupt cached file
       (`except OSError: pass`), and returns `None`.
     - On valid hit: touches LRU timestamp on the open fd (`os.utime(fh.fileno(),
       None)` on POSIX, `os.utime(target_path, None)` on Windows, both wrapped
       in `except OSError: pass`) and returns the deeply frozen `CommitManifest`.
- **`put_commit(root_uri, dataset_name, raw_bytes, manifest)`**:
  - Skips caching (logs `logger.debug`) if `len(raw_bytes) >
    self.config.max_manifest_bytes` or (`self.config.max_bytes is not None and
    len(raw_bytes) > self.config.max_bytes`).
  - Writes `raw_bytes` to sibling temp file `.kirin-tmp-<uuid4_hex>` (`0o600`),
    registers the temp path in an in-process active-temps set, flushes, closes,
    publishes via `os.replace(tmp_path, target_path)`, unlinks `tmp_path` and
    unregisters in `finally`.
  - Records `len(raw_bytes)` toward the amortized eviction trigger and runs
    `maybe_evict(protected_paths=(target_path,))` best-effort.

### Blob Caching Behavior (`get_blob_path` / `get_or_fetch_blob`)

1. Validate `expected_hash` (`validate_sha256`) and `expected_size`
   (`type(v) is int and v >= 0`, else `ValueError`).
2. Compute target path under `catalogs/<catalog_id>/blobs/<h[:2]>/<h[2:]>`
   (`"per_catalog"`) or `shared-blobs/<h[:2]>/<h[2:]>` (`"shared"`).
3. **`get_blob_path` (cache hit check)**:
   - Walk components from `<cache_root>` to target checking no symlink/junction
     (`CachePermissionError` propagates — never silently use a symlinked cache).
   - If absent -> return `None`.
   - Open without following symlinks (`os.O_RDONLY | os.O_NOFOLLOW` on POSIX;
     Win32 `CreateFileW` with `FILE_FLAG_OPEN_REPARSE_POINT` on Windows) inside
     `with os.fdopen(...) as fh:`:
     - Verify `stat.S_ISREG(st.st_mode)` and `st.st_size == expected_size`.
     - When `config.verify_on_hit == "sha256"` (default): verify
       `hashlib.file_digest(fh, "sha256").hexdigest() == expected_hash`.
     - On size or hash mismatch: log `logger.warning("Evicting corrupt cached
       blob: {!r}", expected_hash)`, unlink (`except OSError: pass`), and
       return `None`.
     - On valid hit: update LRU timestamp via `os.utime(fh.fileno(), None)` on
       POSIX (`os.utime(target_path, None)` on Windows), wrapped in
       `except OSError: pass`, and return `target_path`.
4. **`get_or_fetch_blob` (miss fill)**:
   - Check `get_blob_path(...)`; on hit return `(path, True)`.
   - If `self.config.max_bytes is not None and expected_size >
     self.config.max_bytes`: raise `CacheEntryTooLargeError`.
   - Create parent shard directory (`0o700`, verifying no symlink/junction).
   - Create sibling temp file `.kirin-tmp-<uuid4_hex>` (`0o600`, `O_CREAT |
     O_EXCL | O_WRONLY | O_NOFOLLOW`), registering it in the in-process
     active-temps set so concurrent eviction never treats an active slow
     download as stale (and refreshing temp `mtime` every ~60s during multi-
     minute downloads).
   - Stream chunks from `blob_store.iter_verified_chunks(expected_hash,
     expected_size)` into temp file (verifies SHA-256 and exact length before
     exiting; raises `IntegrityError` on mismatch).
   - Flush, close, and publish atomically via `os.replace(tmp_path,
     target_path)`. Unlink `tmp_path` and unregister in `finally` on error.
   - Update amortized eviction counter and call
     `maybe_evict(protected_paths=(target_path,))` best-effort.
   - Return `(target_path, False)`.

### Verified Seekable Handle (`open_verified` / `open_verified_blob`)

`open_verified_blob(blob_store, expected_hash, expected_size, *, cache=None,
root_uri=None)` (delegated to by `LocalCache.open_verified`):

1. Acquire a verified seekable handle `fh` inside an acquisition helper
   (outside the final `yield` so caller errors inside the `with` body never
   trigger fallback):
   - If `cache is not None`:
     - Require `root_uri is not None` (else `ValueError`).
     - Attempt up to 2 tries on non-`StorageError` `FileNotFoundError` (handles
       concurrent cross-process `evict()` removing `cached_path` before open):
       1. `cached_path, _ = cache.get_or_fetch_blob(blob_store, root_uri,
          expected_hash, expected_size)`
       2. Open `cached_path` read-only (`os.O_RDONLY | os.O_NOFOLLOW` on POSIX;
          Win32 `CreateFileW` with `FILE_FLAG_OPEN_REPARSE_POINT` on Windows),
          verify `S_ISREG` and `st_size == expected_size`, and assign `fh`.
     - Explicit clause order (critical because `ObjectNotFoundError` subclasses
       both `StorageError` and `FileNotFoundError`!):
       - `except (IntegrityError, StorageError, CachePermissionError): raise`
         (evaluated **before** `FileNotFoundError` retry and `OSError` fallback
         so missing remote blobs are never retried or swallowed).
       - `except FileNotFoundError:` retry once, then fall through to Step 2.
       - `except (CacheEntryTooLargeError, OSError):` log `logger.warning` and
         fall through to Step 2.
2. Uncached / fallback acquisition (when `fh` was not obtained from cache):
   - Open a private `0o600` `tempfile.TemporaryFile()` (unlinked immediately on
     POSIX; auto-deleted on close on Windows).
   - Stream all chunks from `blob_store.iter_verified_chunks(expected_hash,
     expected_size)` into the temp file (raises `IntegrityError` on mismatch).
   - Seek to `0` and assign `fh`.
3. Single context-manager yield outside the fallback `try/except`:
   `try: yield fh finally: fh.close()`.

### Amortized Bounded LRU Eviction (`evict`), `stats()`, and `clear()`

- **Amortized auto-trigger (`maybe_evict`)**:
  - Automatic eviction inside `get_or_fetch_blob` / `put_commit` does **not**
    walk the cache on every fill (avoiding O(N²) warmup). Under an in-process
    lock, `LocalCache` tracks `bytes_written_since_evict` and
    `last_evict_monotonic` and invokes `evict()` only when `max_bytes is not
    None` and either:
    - `bytes_written_since_evict >= max(1, int(max_bytes *
      EVICT_TRIGGER_WRITE_RATIO))` (5% of budget), OR
    - `time.monotonic() - last_evict_monotonic >= EVICT_MIN_INTERVAL_SECONDS`
      (60s) with `bytes_written_since_evict > 0`.
  - Automatic eviction is a **soft bound**: between sweeps, total cache usage
    may temporarily exceed `max_bytes` by up to ~5% per writer process (or up
    to 60s of writes). Callers needing a strict disk cap can invoke
    `cache.evict()` explicitly, which always executes immediately.
- **Locking**:
  - Uses per-`cache_dir` in-process `threading.Lock` (re-initialized via
    `os.register_at_fork(after_in_child=...)` on POSIX) plus a non-blocking
    exclusive OS lock on `<cache_root>/.evict.lock` (`O_CREAT | O_RDWR |
    O_NOFOLLOW`, `0o600`, POSIX `flock(LOCK_EX | LOCK_NB)` / Windows
    `LockFileEx(LOCKFILE_EXCLUSIVE_LOCK | LOCKFILE_FAIL_IMMEDIATELY)` or
    `msvcrt.LK_NBLCK` at offset `0`).
  - If `.evict.lock` is busy during `evict()`, return immediately with
    `EvictionReport(..., skipped_busy=True)`.
- **Sweep algorithm (`evict`)**:
  1. Walk `catalogs/` and `shared-blobs/` without following symlinks/junctions:
     - Any `.kirin-tmp-*` file not in the current process's active-temps set
       with `now - st_mtime > STALE_TEMP_AGE_SECONDS` is unlinked
       (`cleaned_temp_files += 1`, `except OSError: pass`).
     - Collect `(st_mtime, st_size, path, kind)` for cached blobs and commits,
       summing `total_bytes`.
  2. When `self.config.max_bytes is not None and total_bytes >
     self.config.max_bytes`:
     - `target_bytes = int(self.config.max_bytes * EVICT_LOW_WATERMARK_RATIO)`.
     - Sort entries ascending by `st_mtime`, resolve `protected_paths`, and
       unlink oldest non-protected entries until `total_bytes <= target_bytes`
       (`except (FileNotFoundError, PermissionError): continue`).
  3. Reset `bytes_written_since_evict = 0`, record `last_evict_monotonic`, and
     return `EvictionReport`.
- **`stats()`**:
  - Read-only walk of `catalogs/` and `shared-blobs/` (does not block on
    `.evict.lock`; skips `.evict.lock` and `.kirin-tmp-*` files; ignores
    `FileNotFoundError` from concurrent eviction; counts only valid 32-hex
    catalog directories under `catalogs/`). Returns `CacheStats`.
- **`clear(root_uri=None)`**:
  - Acquires `.evict.lock` with a bounded 30s retry loop (mapping timeout to
    `CacheError`).
  - Removes all cached blobs and commits across `catalogs/` and `shared-blobs/`
    when `root_uri is None` (`remaining_bytes=0`, `skipped_busy=False`), or
    removes only `<cache_root>/catalogs/<catalog_id>/` when `root_uri` is
    provided (leaving `shared-blobs/` intact; computes `remaining_bytes` across
    the remaining cache). Returns `EvictionReport`.

## File Materialization (`kirin.cache.materialize`)

### `MaterializationSymlinkGuard` & `copy_or_reflink`

```python
LinkMode: TypeAlias = Literal["auto", "copy", "reflink", "hardlink"]
ViewLinkMode: TypeAlias = Literal["auto", "copy", "reflink"]

class MaterializationSymlinkGuard:
    """Enforces symlink/junction containment inside a materialization root."""

    @staticmethod
    def check_dest_root(dest_dir: Path) -> Path:
        """Reject symlink/junction or existing non-directory dest_dir
        (`InvalidPathError`), create if absent, return canonical root.
        """
        ...

    @staticmethod
    def check_target(dest_root: Path, normalized_rel_path: str) -> Path:
        """Walk every component from dest_root downward rejecting symlinks and
        Windows junctions; verify target resolves inside dest_root.
        Raises InvalidPathError on violation.
        """
        ...

    @staticmethod
    def verify_published(dest_root: Path, target: Path) -> None:
        """Post-publish containment check: verify target is not a symlink/junction
        and resolves inside dest_root; unlink target and raise InvalidPathError
        on escape.
        """
        ...

def copy_or_reflink(
    src: Path,
    dst: Path,
    *,
    mode: LinkMode,
    overwrite: bool,
) -> None:
    """Stage src into a sibling `.kirin-mat-<uuid4_hex>` temp file inside
    dst.parent and publish atomically to dst.

    NEVER opens or truncates dst directly (prevents clobbering existing files
    when overwrite=False and prevents rewriting shared hardlink inodes).
    Always unlinks the temp path in finally on any failure.
    """
```

Staging & publish rules inside `copy_or_reflink(src, dst, *, mode, overwrite)`:

1. Create sibling staging path `tmp_path = dst.parent /
   f".kirin-mat-{uuid4().hex}"`.
2. Populate `tmp_path` from `src` (opened with `O_NOFOLLOW` on POSIX /
   `FILE_FLAG_OPEN_REPARSE_POINT` on Windows):
   - **`"reflink"` / `"auto"`**:
     - macOS (`darwin`): `libc.clonefile(src_b, tmp_b, CLONE_NOFOLLOW)`
       (creates `tmp_path` atomically; if it fails, unlink `tmp_path` if
       created).
     - Linux (`linux`): open fresh `tmp_path` (`O_CREAT | O_EXCL | O_WRONLY |
       O_NOFOLLOW`, `0o600`), run `fcntl.ioctl(dst_fd, FICLONE, src_fd)`; on
       failure close and unlink `tmp_path` (see errno table below).
   - **`"copy"`**: open fresh `tmp_path` (`O_CREAT | O_EXCL | O_WRONLY |
     O_NOFOLLOW`, `0o600`) and stream-copy `src` in chunks.
   - **`"hardlink"` (explicit opt-in only)**:
     - Caller (`materialize_commit`) MUST verify `cache.config.verify_on_hit ==
       "sha256"` (else raise `CacheError` — forbids unprotected hardlinks with
       size-only verification).
     - Set `src` read-only (`os.chmod(src, 0o400)` on POSIX; note cached blob
       transitions from `0o600` to `0o400`), create `os.link(src, tmp_path)`
       (mapping `EXDEV`, `ENOTSUP`, `EOPNOTSUPP`, `EPERM`, and `EMLINK` to
       `CacheError` so explicit `link_mode="hardlink"` fails loudly on
       unsupported/cross-device filesystems instead of falling back to a remote
       download), then `fstat` both `src` and `tmp_path` to confirm identical
       `(st_ino, st_dev)` and `(st_mode & 0o222) == 0`; if verification fails
       (concurrent replace race), unlink `tmp_path` and fall back to `"copy"`.
3. **Unified atomic publish (`tmp_path` -> `dst`)**:
   - `overwrite=True`: `os.replace(tmp_path, dst)` (replaces directory entry
     atomically; never writes through an existing symlink or hardlinked inode).
   - `overwrite=False`:
     - POSIX: `os.link(tmp_path, dst)` followed by `os.unlink(tmp_path)`
       (atomic no-clobber; raises `FileExistsError` on race; on filesystems
       lacking hardlinks, use `renameat2(RENAME_NOREPLACE)` where available).
     - Windows: `os.rename(tmp_path, dst)` (atomically raises `FileExistsError`
       if `dst` exists).
4. Always unlink `tmp_path` in `finally` if it still exists.

Reflink errno handling table:

| Platform / Errno | `mode="auto"` | `mode="reflink"` |
| --- | --- | --- |
| `EXDEV`, `ENOTSUP`, `EOPNOTSUPP`, `EINVAL`, `EPERM`, `ENOSYS`, or Windows | Unlink `tmp_path` (if created) and fall back to `"copy"` | Unlink `tmp_path` (if created) and raise `CacheError` |
| `ENOENT` (source evicted concurrently) | Propagate `FileNotFoundError` for caller retry/fallback | Propagate `FileNotFoundError` |
| Other `OSError` (`ENOSPC`, `EACCES`, etc.) | Unlink `tmp_path` and propagate `OSError` | Unlink `tmp_path` and propagate `OSError` |

### `materialize_commit`

```python
def materialize_commit(
    commit: CommitManifest,
    blob_store: BlobStore,
    dest_dir: Path,
    *,
    cache: LocalCache | None = None,
    root_uri: str | None = None,
    paths: Sequence[str] | None = None,
    link_mode: LinkMode = "auto",
    overwrite: bool = False,
) -> MaterializeReport: ...
```

Trust assumption: `dest_dir` must not be concurrently modified by untrusted
principals during materialization. `MaterializationSymlinkGuard` blocks all
pre-existing symlinks/junctions (using component-wise `O_NOFOLLOW |
O_DIRECTORY` `dir_fd` traversal on POSIX where supported) and verifies
post-publish containment.

Execution steps:

1. **Validate inputs upfront**:
   - Validate `link_mode in ("auto", "copy", "reflink", "hardlink")`,
     `type(overwrite) is bool`, and (`cache is None or root_uri is not None`,
     else `ValueError`).
   - If `link_mode == "hardlink"` and `cache is not None` and
     `cache.config.verify_on_hit != "sha256"`: raise `CacheError`.
   - Resolve `selected_paths`: `sorted(commit.files.keys())` if `paths is None`,
     else sorted deduplicated normalized paths verified present in
     `commit.files` (else `CommitFileNotFoundError`).
   - `dest_root = MaterializationSymlinkGuard.check_dest_root(dest_dir)`.
2. **Pre-flight containment & `overwrite=False` check**:
   - For every `rel_path` in `selected_paths`: call
     `target = MaterializationSymlinkGuard.check_target(dest_root, rel_path)`;
     if `not overwrite and os.path.lexists(target)`: raise `FileExistsError`.
3. **Materialize each file** (tracking `cache_hits = 0`, `cache_misses = 0`):
   - Create parent dirs under `dest_root`, re-checking
     `MaterializationSymlinkGuard.check_target(dest_root, rel_path)`.
   - If `cache is not None`:
     - Try up to **2 attempts** on non-`StorageError` `FileNotFoundError`
       (handles concurrent cross-process `evict()` removing `cached_path`
       before staging):
       1. `cached_path, hit = cache.get_or_fetch_blob(blob_store, root_uri,
          entry.hash, entry.size)`
       2. `copy_or_reflink(cached_path, target, mode=link_mode,
          overwrite=overwrite)`
       3. On success: `cache_hits += int(hit)`, `cache_misses += int(not hit)`.
     - Explicit clause order (evaluated in exact sequence):
       1. `except (IntegrityError, StorageError, CachePermissionError,
          InvalidPathError, FileExistsError): raise` (never retry or swallow
          remote `ObjectNotFoundError`, integrity, permission, symlink, or
          no-clobber errors; explicit `link_mode="reflink"` / `"hardlink"`
          `CacheError` also propagates).
       2. `except FileNotFoundError:` retry once, then fall back to
          `blob_store.download_verified(...)`.
       3. `except (CacheEntryTooLargeError, OSError):` log `logger.warning`,
          fall back to `blob_store.download_verified(entry.hash, entry.size,
          target, overwrite=overwrite)`, `cache_misses += 1`.
   - If `cache is None`:
     - Call `blob_store.download_verified(entry.hash, entry.size, target,
       overwrite=overwrite)`, `cache_misses += 1`.
   - Call `MaterializationSymlinkGuard.verify_published(dest_root, target)`.
4. Return `MaterializeReport` with sorted `MappingProxyType` of paths,
   `cache_hits`, `cache_misses`, and `total_bytes`.

### `LocalFileView` (`collections.abc.Mapping[str, Path]`)

```python
class LocalFileView(Mapping[str, Path]):
    """Read-only lazy mapping of logical path -> staged local Path.

    Must be used as a context manager. Staged files preserve nested relative
    paths and original extensions under a private 0o700 staging directory,
    populated via reflink/copy from LocalCache (link_mode excludes "hardlink"
    so user edits can never mutate cached files). Staging directory is removed
    on __exit__ while persistent LocalCache entries remain warm.
    """

    def __init__(
        self,
        commit: CommitManifest,
        blob_store: BlobStore,
        *,
        cache: LocalCache | None = None,
        root_uri: str | None = None,
        link_mode: ViewLinkMode = "auto",
    ) -> None: ...

    def __enter__(self) -> LocalFileView: ...
    def __exit__(self, exc_type, exc_val, exc_tb) -> None: ...

    def __getitem__(self, logical_path: str) -> Path: ...
    def __iter__(self) -> Iterator[str]: ...
    def __len__(self) -> int: ...
    def __contains__(self, logical_path: object) -> bool: ...

    def materialize_all(self) -> Mapping[str, Path]: ...
    def materialized_paths(self) -> tuple[str, ...]: ...
```

Contract invariants:

- **Strict `Mapping` conformance**:
  - `len(view)` -> `len(commit.files)` (zero downloads).
  - `iter(view)` / `view.keys()` -> sorted logical paths (zero downloads).
  - `path in view` -> returns `False` on non-`str` or invalid path, else checks
    `normalize_logical_path(path) in commit.files` (zero downloads).
  - `view[logical_path]` -> normalizes `logical_path` (mapping
    `InvalidPathError` or non-`str` to `KeyError` so `view.get(bad_key)` and
    `__contains__` obey `Mapping` semantics!), checks `commit.files` (else
    `KeyError`), and on first access materializes ONLY that path via
    `materialize_commit(..., paths=[norm_path], link_mode=self._link_mode)`
    into the private staging dir, caching the staged `Path` for the context
    lifetime.
  - `view.values()`, `view.items()`, `dict(view)`, and `view == other` inherit
    standard `Mapping` behavior and materialize every file lazily (matching
    `view.keys()` 1-for-1).
  - `view.materialized_paths()` returns sorted logical paths already fetched in
    this view without triggering downloads.
- **Context lifecycle, thread-safety & fork-safety**:
  - Rejects `link_mode="hardlink"` with `ValueError` (`ViewLinkMode` allows
    only `"auto"`, `"copy"`, `"reflink"`).
  - Rejects `cache is not None and root_uri is None` with `ValueError`.
  - Accessing `view[...]` or `materialize_all()` before `__enter__()` or after
    `__exit__()` raises `RuntimeError`. Re-entering raises `RuntimeError`.
  - `__enter__()` creates a private `0o700` staging dir via
    `tempfile.mkdtemp(prefix="kirin-view-")` and registers the active view in a
    weak-reference set. An `os.register_at_fork(after_in_child=...)` hook on
    POSIX re-initializes the registry's `threading.Lock` in the child (without
    acquiring the parent's lock) and marks all inherited views inactive (so a
    forked child never deadlocks or runs `shutil.rmtree` on the parent's active
    staging dir).
  - `__exit__()` removes the staging dir via `shutil.rmtree` (logging warning
    rather than masking body exceptions). Empty commits return an active empty
    `LocalFileView` (`len(view) == 0`).
  - Per-view `threading.Lock` serializes concurrent `view[same_path]` lookups.

## Error Handling

Cache-layer exceptions added to `kirin.exceptions` (inheriting from
`KirinError`):

| Condition | Kirin Exception | Parent Class(es) |
| --- | --- | --- |
| Invalid `KIRIN_CACHE_DIR` / `XDG_CACHE_HOME` / `LOCALAPPDATA`, unsupported explicit `link_mode="reflink"` or `"hardlink"`, `link_mode="hardlink"` with `verify_on_hit!="sha256"`, `.evict.lock` timeout in `clear()` | `CacheError` | `KirinError` |
| Existing `<cache_root>` owned by another UID, POSIX mode has group/other bits (`& 0o077 != 0`), or symlink/junction detected at or inside `<cache_root>` | `CachePermissionError` | `CacheError` |
| Requested blob exceeds configured `CacheConfig.max_bytes` | `CacheEntryTooLargeError` | `CacheError` |

Exception propagation rules (explicit `isinstance` order):

- `IntegrityError` and `StorageError` (including `ObjectNotFoundError` and
  `ObjectAlreadyExistsError`, which also subclass `OSError`) **always
  propagate** and are never caught by cache-local `OSError` fallback handlers.
- `CachePermissionError` fails loudly from `LocalCache.__init__()`,
  `get_blob_path()`, `get_or_fetch_blob()`, `open_verified()`, and
  `materialize_commit()`. Inside `CommitCache.get_commit()` / `put_commit()`,
  all `CacheError` and `OSError` are logged via `logger.warning` and fall back
  to `StorageBackend` per the `CommitCache` protocol.

## Edge Cases

- **Concurrent multi-process cache fill + eviction race**: Two processes fill
  blob `H` concurrently via distinct `.kirin-tmp-<uuid4_hex>` files and
  converge via `os.replace()`. If another process evicts `cached_path` right
  before `open_verified()` / `materialize_commit()` reads it, the caller
  retries once on `FileNotFoundError` and falls back to `BlobStore` on a second
  miss.
- **Multi-hour slow download during eviction**: Active temp paths held by the
  current process are exempted from stale-temp cleanup, and long downloads
  refresh temp `mtime` every ~60s so another process's `evict()` does not treat
  an active transfer as stale.
- **Blob larger than `CacheConfig.max_bytes`**: `get_or_fetch_blob()` raises
  `CacheEntryTooLargeError`; `open_verified_blob()`, `materialize_commit()`,
  and `LocalFileView` fall back cleanly to verified `BlobStore` streaming.
- **Manifest larger than `CacheConfig.max_manifest_bytes`**: `put_commit()`
  skips caching; `get_commit()` unlinks any oversize cached manifest and
  returns `None`.
- **In-place user edits**: Default `link_mode="auto"` stages every file via
  CoW reflink or copy into a fresh sibling temp path before atomic publish,
  keeping cached blobs isolated from user edits and protecting against
  hardlink-inode poisoning even if a destination previously held a hardlink.
- **Windows open-file eviction & reparse points**: `evict()` skips busy files
  on `PermissionError`; component walks reject both `os.path.islink()` and
  `os.path.isjunction()`, and temp/lock files use `FILE_FLAG_OPEN_REPARSE_POINT`.
- **Process `fork()` with active `LocalCache` or `LocalFileView`**:
  `os.register_at_fork(after_in_child=...)` re-initializes the eviction lock
  registry and marks inherited `LocalFileView` instances inactive in the child.

## Dependencies

- **`kirin.storage`**: `CommitManifest`, `FileEntry`, `COMMIT_MAX_BYTES`,
  `parse_commit_manifest`, `validate_dataset_name`, `validate_sha256`,
  `normalize_logical_path`, `kirin.exceptions.*`.
- **`kirin.engine`**: `BlobStore`, `CommitCache`.
- **`loguru`**: Structured logging of cache hits/misses, self-healing warnings
  (escaped with `{!r}`), and eviction summaries.
- **Python standard library**: `collections.abc`, `contextlib`, `ctypes`
  (macOS `clonefile` / Windows `CreateFileW` & `LockFileEx`), `dataclasses`,
  `fcntl` (Linux `FICLONE` / POSIX `flock`), `hashlib`, `msvcrt`, `os`,
  `pathlib`, `shutil`, `stat`, `sys`, `tempfile`, `threading`, `time`, `types`,
  `typing`, `uuid`, `weakref`.

## Related Documents

- [High-Level Design](../../high-level-design.md)
- [Storage Backend & On-Disk Format LLD](../storage-backend/LLD.md)
- [Commit Engine & Concurrency LLD](../commit-engine/LLD.md)
- [Cache Storage EARS](./cache-storage-EARS.md)
- [Cache Eviction EARS](./cache-eviction-EARS.md)
- [Materialization EARS](./materialization-EARS.md)
