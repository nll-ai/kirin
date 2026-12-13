# Python Library API - Low-Level Design

**Created**: 2026-12-11
**HLD Link**: ../../high-level-design.md

## Overview

This document specifies Kirin's public Python facade (`kirin`, `kirin.api`,
and `kirin.query`):

- **`Catalog`**: entry point for managing datasets, catalog-wide garbage
  collection (`gc()`), and backend CAS verification (`verify_cas()`).
- **`Dataset`**: linear-history handle with explicit attached vs. detached
  checkout state, ergonomic `add_files` normalization (zero magic serialization
  or call-stack inspection), optimistic concurrency tracking, history/diffing,
  and file-access delegation.
- **`Commit`** and **`File`**: immutable snapshot and file-handle wrappers
  exposing verified reads, seekable handles, atomic downloads, directory
  materialization, and predictable lazy `LocalFileView` access.
- **`kirin.query`**: pure, type-strict metadata and tag query helpers for
  filtering commits.
- **Packaging & dependency boundary**: clean-slate Python `pixi` package
  depending strictly on `obstore`, `loguru`, and the Python standard library.

No module in `kirin.api` or `kirin.query` imports `obstore` directly; backend
construction flows solely through `kirin.storage.resolve_backend()`.

## Context

Per the [High-Level Design](../../high-level-design.md) and the three lower
LLDs:

- Core `kirin` is a library-first package with minimal runtime dependencies
  (`obstore`, `loguru`, stdlib) and excludes web UI, CLI, notebook widgets,
  and automatic ML/plot serialization (HLD Goals 1 & 5, Decision 5, Non-Goals).
- Repositories open from a privileged URI + optional `storage_options` or an
  injected `StorageBackend` / `obstore` store, with strict credential scrubbing
  and no provider-specific auth kwargs on `Catalog` or `Dataset` (HLD
  Decision 7, [Storage Backend LLD](../storage-backend/LLD.md)).
- Core versioning, CAS concurrency, and catalog GC delegate to `CommitEngine`,
  `BlobStore`, and `GarbageCollector`
  ([Commit Engine LLD](../commit-engine/LLD.md)).
- Caching defaults via `default_cache_enabled(backend.root_uri)` (`False` for
  `file://` and `memory://`; `True` for remote stores), verified seekable reads
  delegate to `open_verified_blob()`, and checkouts delegate to
  `materialize_commit()` and `LocalFileView`
  ([Local Cache LLD](../local-cache/LLD.md)).

## Component Architecture

```text
┌───────────────────────────────────────────────────────────────────┐
│  kirin.__init__ (public re-exports — see Public Exports section)  │
└───────────────────────────────┬───────────────────────────────────┘
                                │
┌───────────────────────────────▼───────────────────────────────────┐
│  kirin.api & kirin.query (pure Python — zero obstore imports)     │
│  ┌─────────────┐ ┌──────────────┐ ┌────────────┐ ┌──────────────┐ │
│  │ catalog.py  │ │ dataset.py   │ │ commit.py  │ │ query.py     │ │
│  │ - Catalog   │ │ - Dataset    │ │ - Commit   │ │ - metadata_* │ │
│  │ - resolve_  │ │ - normalize_ │ │ - File     │ │ - find_      │ │
│  │   cache()   │ │   add_files()│ │            │ │   commits()  │ │
│  └──────┬──────┘ └──────┬───────┘ └─────┬──────┘ └──────────────┘ │
└─────────┼───────────────┼───────────────┼─────────────────────────┘
          │               │               │
┌─────────▼───────────────▼───────────────▼─────────────────────────┐
│  kirin.cache (LocalCache, open_verified_blob, materialize_commit, │
│               LocalFileView, default_cache_enabled)               │
│  kirin.engine (CommitEngine, BlobStore, GarbageCollector, diff)   │
│  kirin.storage (resolve_backend, StorageBackend, diagnostics)     │
└───────────────────────────────────────────────────────────────────┘
```

## Public Exports & Packaging Boundary

### Package Dependencies (`pyproject.toml`)

- `requires-python = ">=3.13"`
- Core runtime `[project.dependencies]`:
  - `obstore`
  - `loguru`
- Optional authentication extras (`[project.optional-dependencies]`, detailed in
  the [Authentication & Remote Proxy LLD](../auth/LLD.md)): `aws`, `gcp`,
  `azure`, and `all-auth` (imported lazily only inside `kirin.auth.cloud`).
- Zero web, UI, CLI, notebook, or cloud-SDK packages (`fastapi`, `uvicorn`,
  `jinja2`, `boto3`, `s3fs`, `gcsfs`, `pillow`, `keyring`, `anywidget`,
  `typer`, `ipynbname`, `json5`, `pyprojroot`) in core dependencies.
- Logging etiquette: `kirin` imports `from loguru import logger` and never
  adds, removes, or mutates global `loguru` sinks on import. Documentation
  advises callers to configure sinks with `diagnose=False` in production (and
  `logger.disable("kirin")` to silence library logs).

### Top-Level Exports (`kirin.__all__` & `kirin.query.__all__`)

`kirin.__all__`:

- **Core classes**: `Catalog`, `Dataset`, `Commit`, `File`
- **Engine types & sentinels**: `FileAddition`, `CommitResult`, `CommitDiff`,
  `GCReport`, `UnsetType`, `UNSET`
- **Manifest & storage protocol types** (enabling third-party `StorageBackend`
  adapters and typed callers): `StorageBackend`, `ObjectInfo`,
  `ObjectVersion`, `GetResponse`, `ListDelimiterResult`, `HeadManifest`,
  `CommitManifest`, `FileEntry`, `verify_cas_support`
- **Cache & materialization types**: `CacheConfig`, `CacheStats`,
  `EvictionReport`, `LocalCache`, `LocalFileView`, `MaterializeReport`,
  `LinkMode`, `ViewLinkMode`
- **Query & auth subpackages**: `MetadataPredicate`, `query` (and `kirin.auth`
  is a public subpackage with its own `kirin.auth.__all__` defined in the
  [Authentication & Remote Proxy LLD](../auth/LLD.md))
- **Exceptions**: `KirinError` plus all storage, engine, and cache exception
  subclasses from `kirin.exceptions`

`kirin.query.__all__`:

- `MetadataPredicate`, `get_metadata_value`, `metadata_exists`,
  `metadata_equals`, `metadata_in`, `metadata_gt`, `metadata_gte`,
  `metadata_lt`, `metadata_lte`, `find_commits`

## Internal Configuration Helpers (`kirin.api`)

`resolve_cache()` (in `kirin.api.catalog`) and `normalize_add_files()` (in
`kirin.api.dataset`) are internal module helpers (not in `kirin.__all__`,
named without leading underscores per project code-style guidelines).

### Cache Option Resolution (`resolve_cache`)

```python
CacheOption: TypeAlias = bool | CacheConfig | LocalCache | None

def resolve_cache(
    cache: CacheOption,
    root_uri: str,
) -> LocalCache | None:
    """Resolve user cache argument against default_cache_enabled(root_uri)."""
```

| `cache` Value | Result |
| --- | --- |
| `None` | `LocalCache(CacheConfig())` if `default_cache_enabled(root_uri)` else `None` |
| `False` | `None` (caching explicitly disabled) |
| `True` | `LocalCache(CacheConfig())` (caching explicitly enabled, even on `file://` or `memory://`) |
| `CacheConfig` instance | `LocalCache(cache)` |
| `LocalCache` instance | Returned directly (shared instance) |
| Any other type | Raises `TypeError` |

Note: `bool` is checked with `type(cache) is bool` (rejecting non-bool ints).

### `add_files` Normalization (`normalize_add_files`)

```python
FileSource: TypeAlias = Path | str | bytes | BinaryIO
AddFilesInput: TypeAlias = (
    Mapping[str, FileSource] | Sequence[Path | str | FileAddition]
)

def normalize_add_files(
    add_files: AddFilesInput | None,
) -> tuple[FileAddition, ...]:
    """Convert ergonomic add_files input into explicit FileAddition tuples."""
```

Strict, zero-magic conversion rules:

1. `None` or empty mapping/sequence -> `()`.
2. Bare `str` or `bytes` passed directly as `add_files` (e.g.
   `add_files="a.csv"`) -> raises `TypeError` (prevents iterating characters or
   byte integers).
3. **`Mapping[str, FileSource]`**:
   - Each key must be a `str` (else `TypeError`; normalized by `CommitEngine`
     via `normalize_logical_path()`).
   - Each value:
     - `str` -> converted to `Path(value)` (ALWAYS a local filesystem path,
       never literal text bytes).
     - `Path` or `bytes` -> passed as `FileAddition(logical_path=key,
       source=value)`.
     - Binary stream: explicitly **reject** `isinstance(value, io.TextIOBase)`
       with `TypeError` ("text-mode streams are not supported; open in binary
       mode `'rb'` or pass `bytes`"). Accept readable binary streams
       (`isinstance(value, io.IOBase)` with callable `read`, or duck-typed
       readable binary streams not subclassing `io.TextIOBase`). Note: if a
       custom non-`TextIOBase` stream yields `str` instead of `bytes` during
       Pass 1, `BlobStore.put_blob()` raises `TypeError`.
     - Any other value (e.g. `int`, scikit-learn model, matplotlib figure) ->
       raises `TypeError` explaining supported source types.
4. **`Sequence[Path | str | FileAddition]`** (excluding `str` and `bytes`):
   - `FileAddition` -> passed through unchanged (its `.source` is validated
     with the same binary-stream / non-`TextIOBase` check above).
   - `Path` or `str` -> converted to `p = Path(item)`; logical path defaults to
     `p.name` (basename). Rejects paths with empty `.name` (e.g. `""`, `"/"`,
     `"."`) with `InvalidPathError`. (Use the `Mapping` form or `FileAddition`
     for nested logical paths; duplicate basenames such as
     `["train/data.csv", "test/data.csv"]` are rejected upfront by
     `CommitEngine` with `InvalidPathError`.)
   - Any other item type -> raises `TypeError` (explicitly rejecting automatic
     ML/plot object serialization per HLD Non-Goals).
5. Any other top-level type for `add_files` -> raises `TypeError`.

## `Catalog` API (`kirin.api.catalog`)

```python
RootInput: TypeAlias = str | Path | StorageBackend | Any  # obstore ObjectStore

class Catalog:
    """Thread-safe entry point managing datasets under one catalog root."""

    def __init__(
        self,
        root: RootInput,
        *,
        storage_options: Mapping[str, Any] | None = None,
        cache: CacheOption = None,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        max_manifest_bytes: int = COMMIT_MAX_BYTES,
    ) -> None: ...

    @property
    def root_uri(self) -> str: ...

    @property
    def backend(self) -> StorageBackend: ...

    @property
    def cache(self) -> LocalCache | None: ...

    def datasets(self) -> list[str]: ...
    def has_dataset(self, name: str) -> bool: ...
    def __len__(self) -> int: ...
    def __contains__(self, name: object) -> bool: ...

    def create_dataset(
        self,
        name: str,
        description: str = "",
        *,
        exist_ok: bool = False,
    ) -> Dataset: ...

    def get_dataset(
        self,
        name: str,
        *,
        create_if_missing: bool = False,
    ) -> Dataset: ...

    def delete_dataset(
        self,
        name: str,
        *,
        missing_ok: bool = False,
    ) -> None: ...

    def gc(
        self,
        *,
        older_than: timedelta = timedelta(hours=24),
        dry_run: bool = True,
        delete_orphan_commits: bool = True,
    ) -> GCReport: ...

    def verify_cas(self) -> None: ...

    def __repr__(self) -> str:
        """Return f'Catalog(root_uri={self.root_uri!r})' (never leaks secrets)."""
```

Behavior contracts:

- **Construction**:
  1. `backend = resolve_backend(root, storage_options=storage_options)`
     (never retains `storage_options` on `Catalog`). Note: `Catalog.backend`
     exposes the configured `StorageBackend` as a trusted same-principal
     surface (for advanced diagnostics/custom tools); never serialize or expose
     `backend` to untrusted callers.
  2. `local_cache = resolve_cache(cache, backend.root_uri)`.
  3. Builds one shared `BlobStore(backend, chunk_size=chunk_size)`, one shared
     `CommitEngine(backend, blob_store=blob_store, commit_cache=local_cache,
     max_manifest_bytes=max_manifest_bytes)`, and one `GarbageCollector(backend,
     commit_engine=engine)`.
- **`datasets()` / `__len__()` / `has_dataset(name)` / `__contains__(name)`**:
  - `datasets()` delegates to `engine.list_datasets()` (sorted valid names with
    existing `head.json`).
  - `len(catalog)` returns `len(catalog.datasets())`.
  - `has_dataset(name)` validates `name` (`TypeError`/`InvalidPathError` on
    invalid name) and returns `engine.dataset_exists(name)`.
  - `name in catalog` returns `False` for non-`str` or invalid dataset names
    (never raises on membership check), else `engine.dataset_exists(name)`.
- **`create_dataset(name, description="", *, exist_ok=False)`**:
  - Calls `head = engine.create_dataset(name, description=description,
    exist_ok=exist_ok)` and returns a `Dataset` sharing `Catalog`'s `engine`
    and `cache`, initialized attached to `head`.
- **`get_dataset(name, *, create_if_missing=False)`**:
  - When `create_if_missing=True`: calls `self.create_dataset(name,
    exist_ok=True)`.
  - When `create_if_missing=False` (default — zero repository writes, safe on
    read-only buckets): calls `head_state = engine.read_head(name)`. If `None`,
    raises `DatasetNotFoundError(name)`. Otherwise returns an attached
    `Dataset` sharing `Catalog`'s `engine` and `cache` with observed head
    `head_state[0]`.
- **`delete_dataset(name, *, missing_ok=False)`**:
  - Delegates to `engine.delete_dataset(name, missing_ok=missing_ok)`. Does
    not delete shared blobs (reclaimed via `catalog.gc()`). Note: immutable
    commit manifests already cached in `LocalCache` may remain on disk until
    LRU eviction or `catalog.cache.clear(root_uri=catalog.root_uri)`
    (harmless: `datasets()`, `has_dataset()`, and `get_dataset()` always
    consult live `head.json`).
- **`gc(...)`**: delegates to `GarbageCollector.collect(...)` (defaults to
  `older_than=timedelta(hours=24)`, `dry_run=True`,
  `delete_orphan_commits=True`). **Operational precondition (HLD Decision 6)**:
  requires catalog write quiescence (no concurrent commits during the sweep);
  GC Step 6 also revalidates every dataset head before deleting and aborts with
  `ConcurrentCommitError` on detected mutation.
- **`verify_cas()`**: delegates to `verify_cas_support(self.backend)`.

## `Dataset` API (`kirin.api.dataset`)

```python
class Dataset:
    def __init__(
        self,
        root: RootInput,
        name: str,
        *,
        storage_options: Mapping[str, Any] | None = None,
        cache: CacheOption = None,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        max_manifest_bytes: int = COMMIT_MAX_BYTES,
    ) -> None: ...

    @classmethod
    def from_components(
        cls,
        name: str,
        engine: CommitEngine,
        *,
        cache: LocalCache | None = None,
        initial_head: HeadManifest | None | UnsetType = UNSET,
    ) -> Dataset:
        """Trusted in-process factory (advanced/internal; CommitEngine lives in
        kirin.engine) sharing an existing CommitEngine and LocalCache.
        Validates name via validate_dataset_name(); initial_head is treated as
        an observation snapshot always revalidated via CAS on write.
        """
        ...

    # --- Identity & state ---
    @property
    def name(self) -> str: ...
    @property
    def root_uri(self) -> str: ...
    @property
    def description(self) -> str: ...
    @property
    def is_detached(self) -> bool: ...
    @property
    def current_commit(self) -> Commit | None: ...
    @property
    def files(self) -> Mapping[str, File]: ...

    # --- Lifecycle & metadata ---
    def exists(self) -> bool: ...
    def latest_commit(self) -> Commit | None: ...
    def refresh(self) -> Commit | None: ...
    def update_description(self, description: str) -> None: ...

    # --- Linear versioning ---
    def commit(
        self,
        message: str,
        *,
        add_files: AddFilesInput | None = None,
        remove_files: Sequence[str] = (),
        metadata: Mapping[str, Any] | None = None,
        tags: Sequence[str] = (),
        expected_parent: str | None | UnsetType = UNSET,
        skip_if_no_changes: bool = False,
    ) -> CommitResult: ...

    def checkout(self, commit_ref: str | None = None) -> Commit | None: ...
    def get_commit(self, commit_ref: str) -> Commit: ...
    def iter_history(
        self,
        *,
        start_ref: str | None = None,
        limit: int | None = None,
    ) -> Iterator[Commit]: ...
    def history(
        self,
        *,
        start_ref: str | None = None,
        limit: int | None = None,
    ) -> list[Commit]: ...
    def compare_commits(
        self, older_ref: str, newer_ref: str
    ) -> CommitDiff: ...
    def find_commits(
        self,
        *,
        tags: Sequence[str] | None = None,
        metadata_filter: MetadataPredicate | None = None,
        limit: int | None = None,
    ) -> list[Commit]: ...

    # --- File access on current_commit ---
    def list_files(self) -> list[str]: ...
    def has_file(self, path: str) -> bool: ...
    def get_file(self, path: str) -> File | None: ...
    def read_bytes(
        self, path: str, *, max_bytes: int | None = None
    ) -> bytes: ...
    def read_text(
        self,
        path: str,
        encoding: str = "utf-8",
        *,
        max_bytes: int | None = None,
    ) -> str: ...
    def open_file(
        self,
        path: str,
        mode: Literal["rb", "r"] = "rb",
        *,
        encoding: str = "utf-8",
        verify: bool = True,
        buffer_size: int = DEFAULT_BUFFER_SIZE,
    ) -> AbstractContextManager[BinaryIO | TextIO]: ...
    def download_file(
        self,
        path: str,
        dest_path: str | Path,
        *,
        overwrite: bool = False,
    ) -> Path: ...
    def materialize(
        self,
        dest_dir: str | Path,
        *,
        paths: Sequence[str] | None = None,
        link_mode: LinkMode = "auto",
        overwrite: bool = False,
    ) -> MaterializeReport: ...
    def local_files(
        self,
        *,
        link_mode: ViewLinkMode = "auto",
    ) -> LocalFileView: ...

    def __repr__(self) -> str:
        """Side-effect-free (no I/O):
        f'Dataset(name={self.name!r}, root_uri={self.root_uri!r},
        detached={self.is_detached})'
        """
```

### Attached vs. Detached State Machine

```text
                    checkout(commit_ref)
  ┌───────────────────┐ ───────────────► ┌──────────────────────────┐
  │  ATTACHED (HEAD)  │                  │  DETACHED (pinned ref)   │
  │  is_detached=False│ ◄─────────────── │  is_detached=True        │
  └───────────────────┘   checkout(None) └──────────────────────────┘
    - commit() & update_description()      - commit() & update_description()
      allowed                                raise DetachedHeadError
    - tracks _observed_head                - current_commit stays pinned
    - history()/find_commits() walk        - history()/find_commits() walk
      from live HEAD                         from pinned commit
    - refresh() updates head & desc        - refresh() updates desc only
```

Exact rules:

1. **Initialization**:
   - Direct `Dataset(root, name, ...)` validates `name` via
     `validate_dataset_name()`, builds backend/cache/engine (never retaining
     `storage_options`; zero repository writes on `__init__`, though a missing
     local root directory may be created per `LocalStore(mkdir=True)`), and
     starts in **attached** state with `_head_loaded = False`,
     `_observed_head: HeadManifest | None = None`, `_active_commit: Commit |
     None = None`.
   - `Catalog.create_dataset()` / `Catalog.get_dataset()` construct via
     `Dataset.from_components(..., initial_head=head_manifest)` in **attached**
     state with `_head_loaded = True` and `_observed_head = head_manifest`.
2. **Reading state**:
   - `exists()`: delegates to `engine.dataset_exists(self.name)`.
   - `current_commit`:
     - When detached: returns the pinned `Commit`.
     - When attached:
       1. If `not _head_loaded`: calls `refresh()` once.
       2. If `_observed_head is None or _observed_head.head is None`: returns
          `None`.
       3. If `_active_commit is None or _active_commit.hash !=
          _observed_head.head`: lazily loads `_active_commit =
          Commit.from_manifest(engine.get_commit(self.name,
          _observed_head.head), engine.blob_store, cache=cache,
          root_uri=self.root_uri)` (translating `CommitNotFoundError` on a live
          `head.head` manifest to `CorruptManifestError`, matching
          `CommitEngine.commit()` and `iter_history()`).
       4. Returns `_active_commit`.
     - This ensures `Catalog.get_dataset()` and `Dataset.update_description()`
       never return a stale `None` while avoiding an unnecessary commit GET
       when callers only inspect `description` or `history()`.
   - `latest_commit()`: reads fresh `head.json` from storage without mutating
     attached/detached checkout state; returns latest `Commit` or `None` if
     dataset absent or empty (translating a missing live `head.head` manifest
     to `CorruptManifestError`).
   - `refresh()`:
     - Calls `head_state = engine.read_head(self.name)`.
     - Sets `_head_loaded = True`.
     - If `head_state is None` (dataset absent or deleted remotely): sets
       `_observed_head = None`; if attached, sets `_active_commit = None` and
       returns `None`; if detached, returns the still-pinned `Commit`.
     - If `head_state is not None`: sets `_observed_head = head_state[0]`; if
       attached, clears stale `_active_commit` if its hash differs from
       `_observed_head.head`, loads `_active_commit` when
       `_observed_head.head is not None` (translating a missing live
       `head.head` manifest to `CorruptManifestError`, else `None`), and
       returns it; if detached, leaves the pinned `Commit` unchanged and
       returns it.
   - `description`: triggers lazy `refresh()` if `not _head_loaded`; returns
     `_observed_head.description` if `_observed_head is not None` else `""`.
   - `update_description(description)`: raises `DetachedHeadError` if
     `self.is_detached`; otherwise calls `new_head =
     engine.update_description(self.name, description)`, sets `_head_loaded =
     True` and `_observed_head = new_head` (keeping `_active_commit` synced if
     its hash matches `new_head.head`, else clearing `_active_commit = None`
     for lazy load on next `current_commit` access).
3. **Committing (`commit`)**:
   - If `self.is_detached`: immediately raises `DetachedHeadError` before any
     validation or I/O.
   - Converts `add_files` via `normalize_add_files(add_files)`.
   - Optimistic parent selection:
     - If caller passed an explicit `expected_parent` (`is not UNSET`): pass it
       verbatim to `engine.commit()`.
     - Else if `_head_loaded` is `True` and `_observed_head is not None`: pass
       `expected_parent = _observed_head.head` (prevents silently committing
       over a concurrent remote commit that this handle never saw; caller
       receives `ConcurrentCommitError` and can call `refresh()` before
       retrying).
     - Else (`_head_loaded` is `False` or dataset has no `head.json` yet): pass
       `expected_parent = UNSET`. Note: calling `commit()` on a standalone
       `Dataset(root, "new_ds")` with no existing `head.json` implicitly
       creates `head.json` atomically via `put_if_absent` (`description=""`,
       `commit_count=1`, raising `ConcurrentCommitError` if another writer
       created it first).
   - On success (both new commit and `skipped=True`): sets `_head_loaded =
     True`, `_observed_head = result.head` (`HeadManifest` returned in
     `CommitResult`, preserving `description` and `commit_count` with zero
     extra GETs), and `_active_commit = Commit.from_manifest(result.manifest,
     engine.blob_store, cache=cache, root_uri=self.root_uri)`, then returns
     `result`.
4. **Checking out (`checkout`)**:
   - `checkout(None)`: reads `head_state = engine.read_head(self.name)`
     (raising `DatasetNotFoundError(self.name)` if `None`) and loads the
     latest `Commit` (if `head_state[0].head is not None`, translating a
     missing live `head.head` manifest to `CorruptManifestError`) **before**
     mutating instance state (exception-safe: a failed `checkout(None)` leaves
     prior checkout state intact). Only after loading succeeds does it set
     `_is_detached = False`, `_head_loaded = True`, `_observed_head =
     head_state[0]`, and `_active_commit`, returning `_active_commit`.
   - `checkout(commit_ref)` (when `commit_ref is not None`): resolves and loads
     verified `Commit` via `self.get_commit(commit_ref)`, then switches to
     **detached** (`_is_detached = True`) with `_active_commit = commit` (even
     if it currently matches latest `HEAD`), and returns `commit`.
5. **History & query scoping (`iter_history` / `history` / `find_commits`)**:
   - `iter_history(start_ref=None, limit=None)` validates `limit` and resolves
     the starting point **eagerly at call time** before returning the
     iterator (so `ds.history(limit=0)` and `ds.find_commits(limit=0)` still
     raise `DatasetNotFoundError` on an absent dataset):
     - If `start_ref is None` and `self.is_detached`: anchors at
       `effective_start = self.current_commit.hash` (matching Git's detached
       `git log` and the pinned checkout model).
     - Otherwise passes `start_ref` straight to `engine.iter_history()`.
   - `history(...)` materializes `list(self.iter_history(...))`.
   - `find_commits(...)` streams `self.iter_history()` into
     `kirin.query.find_commits(...)` (lazy early termination on `limit`).
6. **File-access delegation**:
   - When `self.current_commit` is present: `files`, `list_files()`,
     `has_file(path)`, `get_file(path)`, `read_bytes(...)`, `read_text(...)`,
     `open_file(...)`, `download_file(...)`, `materialize(...)`, and
     `local_files(...)` delegate directly to `self.current_commit`.
   - When `self.current_commit is None`:
     - `files` -> `MappingProxyType({})`
     - `list_files()` -> `[]`
     - `has_file(path)` -> `False`
     - `get_file(path)` -> `None`
     - `read_bytes(path)` / `read_text(path)` / `open_file(path)` /
       `download_file(path, dest)` -> validate `normalize_logical_path(path)`
       then raise `CommitFileNotFoundError(self.name, norm_path)`
     - `materialize(...)` / `local_files(...)` -> raise
       `CommitNotFoundError(self.name, "HEAD")` (an actual commit with
       `files={}` returns an empty `MaterializeReport` / empty
       `LocalFileView`).
7. **Thread-safety**: `Dataset` holds mutable checkout state (`_is_detached`,
   `_observed_head`, `_active_commit`) and is **not** safe for concurrent
   mutation across threads (use immutable `Commit` instances from
   `get_commit()` or separate `Dataset` instances per thread). `Catalog`,
   `Commit`, `File`, `BlobStore`, `CommitEngine`, and `LocalCache` are
   thread-safe.

## `Commit` & `File` APIs (`kirin.api.commit`)

### `File`

Immutable facade wrapping `(path: str, entry: FileEntry)` bound to a
`BlobStore`, optional `LocalCache`, and `root_uri`:

```python
class File:
    @property
    def path(self) -> str: ...              # normalized POSIX logical path
    @property
    def name(self) -> str: ...              # basename: PurePosixPath(path).name
    @property
    def hash(self) -> str: ...              # 64-char lowercase SHA-256 hex
    @property
    def short_hash(self) -> str: ...        # hash[:8]
    @property
    def size(self) -> int: ...              # byte length >= 0
    @property
    def content_type(self) -> str | None: ...
    @property
    def metadata(self) -> Mapping[str, Any]: ...  # deeply frozen

    def read_bytes(self, *, max_bytes: int | None = None) -> bytes: ...
    def read_text(
        self,
        encoding: str = "utf-8",
        *,
        max_bytes: int | None = None,
    ) -> str: ...
    def iter_chunks(
        self, *, chunk_size: int = DEFAULT_CHUNK_SIZE
    ) -> AbstractContextManager[Iterator[bytes]]: ...
    def open(
        self,
        mode: Literal["rb", "r"] = "rb",
        *,
        encoding: str = "utf-8",
        verify: bool = True,
        buffer_size: int = DEFAULT_BUFFER_SIZE,
    ) -> AbstractContextManager[BinaryIO | TextIO]: ...
    def download_to(
        self,
        dest_path: str | Path,
        *,
        overwrite: bool = False,
    ) -> Path: ...
```

Exact read/download behavior on `File`:

- **`read_bytes(max_bytes=None)`**:
  - Whole-file API (use `iter_chunks()` or `open()` for large files).
  - Validates `max_bytes is None or (type(max_bytes) is int and max_bytes >= 1)`
    (`ValueError`); fails fast with `PayloadTooLargeError` if `max_bytes is not
    None and self.size > max_bytes`.
  - When `cache` is configured and `(cache.config.max_bytes is None or
    self.size <= cache.config.max_bytes)`: reads via `open_verified_blob(...)`
    (reuses warm verified `LocalCache`; on cache-local errors,
    `open_verified_blob` falls back to a private verified temp file while
    always propagating `IntegrityError`, `StorageError`, and
    `CachePermissionError`).
  - When `cache is None` or `self.size > cache.config.max_bytes`: delegates
    directly to `blob_store.read_verified_bytes(self.hash, self.size,
    max_bytes=max_bytes)`.
- **`read_text(encoding="utf-8", *, max_bytes=None)`**: calls
  `self.read_bytes(max_bytes=max_bytes).decode(encoding)`.
- **`iter_chunks(chunk_size=DEFAULT_CHUNK_SIZE)`**: delegates directly to
  `blob_store.iter_verified_chunks(self.hash, self.size,
  chunk_size=chunk_size)` (bypasses `LocalCache` intentionally for streaming
  transfers; inherits EOF verification trust boundary).
- **`open(mode="rb", *, encoding="utf-8", verify=True, buffer_size=DEFAULT_BUFFER_SIZE)`**:
  - Rejects any `mode` other than `"rb"` or `"r"` with `ValueError`.
  - `encoding` applies only when `mode == "r"` (ignored when `mode == "rb"`).
  - `buffer_size` applies only when `verify=False` (ignored when
    `verify=True`).
  - When `verify=True` (default): opens verified seekable binary handle via
    `open_verified_blob(blob_store, self.hash, self.size, cache=cache,
    root_uri=root_uri)` (populates cache or private temp file on first read).
  - When `verify=False` (explicit opt-in for unverified remote range
    streaming): logs a `logger.warning("Opening {!r} with verify=False "
    "(unverified remote range reads; bypasses LocalCache)", self.path)` and
    delegates to `blob_store.open_unverified_reader(self.hash, self.size,
    buffer_size=buffer_size)`.
  - When `mode == "r"`: wraps the binary handle in
    `io.TextIOWrapper(raw_fh, encoding=encoding)` inside a context manager whose
    `__exit__` closes the `TextIOWrapper` (which flushes/closes the underlying
    binary handle cleanly).
- **`download_to(dest_path, *, overwrite=False)`**:
  - Enforces **identical symlink and no-clobber safety** across both cached and
    uncached branches (trust assumption: the destination parent directory must
    not be concurrently modified by untrusted principals during download):
    1. Reject if `os.path.islink(dest)` or (Windows) `os.path.isjunction(dest)`
       (`InvalidPathError`).
    2. If `not overwrite and os.path.lexists(dest)`: raise `FileExistsError`.
    3. Reject `".."` path segments inside any non-existent tail of
       `dest_path` (`InvalidPathError`), find the deepest existing ancestor of
       `dest.parent`, resolve it once as `ancestor_resolved`, compute
       `expected_canonical_dest = ancestor_resolved / remaining_rel_parts /
       dest.name`, and create missing parent directories while verifying no
       newly created parent component is a symlink/junction
       (`InvalidPathError`).
    4. When `cache is not None`: attempt up to 2 tries on non-`StorageError`
       `FileNotFoundError` (`cached_path, _ = cache.get_or_fetch_blob(...)`
       then `copy_or_reflink(cached_path, dest, mode="auto",
       overwrite=overwrite)`), with explicit clause order:
       - `except (IntegrityError, StorageError, CachePermissionError,
         InvalidPathError, FileExistsError): raise`
       - `except FileNotFoundError:` retry once, then fall back to
         `blob_store.download_verified(self.hash, self.size, dest,
         overwrite=overwrite)`.
       - `except (CacheEntryTooLargeError, OSError):` log `logger.warning` and
         fall back to `blob_store.download_verified(...)`.
    5. When `cache is None`: call `blob_store.download_verified(self.hash,
       self.size, dest, overwrite=overwrite)`.
    6. Post-publish containment anchored on `ancestor_resolved`: verify
       `not os.path.islink(dest)` and `not os.path.isjunction(dest)` and
       `dest.resolve() == expected_canonical_dest` (unlinking `dest` and
       raising `InvalidPathError` on escape).
- **Equality, Hashing & `__repr__`**:
  - Two `File` instances are equal iff `(self.path, self.hash, self.size,
    self.content_type, dumps_jcs(self.metadata))` are equal.
  - `__hash__`: returns `hash((self.path, self.hash, self.size,
    self.content_type))` (O(1) and consistent with `__eq__`).
  - `__repr__`: `f"File(path={self.path!r}, hash={self.short_hash!r},
    size={self.size})"`.

### `Commit`

Immutable facade wrapping a verified `CommitManifest`:

```python
class Commit:
    @classmethod
    def from_manifest(
        cls,
        manifest: CommitManifest,
        blob_store: BlobStore,
        *,
        cache: LocalCache | None = None,
        root_uri: str | None = None,
    ) -> Commit: ...

    @property
    def manifest(self) -> CommitManifest: ...
    @property
    def hash(self) -> str: ...
    @property
    def short_hash(self) -> str: ...        # hash[:8] (display-only)
    @property
    def dataset_name(self) -> str: ...
    @property
    def parent_hash(self) -> str | None: ...
    @property
    def is_initial(self) -> bool: ...
    @property
    def message(self) -> str: ...
    @property
    def timestamp(self) -> datetime: ...
    @property
    def tags(self) -> tuple[str, ...]: ...
    @property
    def metadata(self) -> Mapping[str, Any]: ...
    @property
    def files(self) -> Mapping[str, File]: ...  # sorted MappingProxyType
    @property
    def file_count(self) -> int: ...
    @property
    def total_size(self) -> int: ...

    def list_files(self) -> list[str]: ...
    def has_file(self, path: str) -> bool: ...
    def get_file(self, path: str) -> File | None: ...
    def read_bytes(
        self, path: str, *, max_bytes: int | None = None
    ) -> bytes: ...
    def read_text(
        self,
        path: str,
        encoding: str = "utf-8",
        *,
        max_bytes: int | None = None,
    ) -> str: ...
    def open_file(
        self,
        path: str,
        mode: Literal["rb", "r"] = "rb",
        *,
        encoding: str = "utf-8",
        verify: bool = True,
        buffer_size: int = DEFAULT_BUFFER_SIZE,
    ) -> AbstractContextManager[BinaryIO | TextIO]: ...
    def download_file(
        self,
        path: str,
        dest_path: str | Path,
        *,
        overwrite: bool = False,
    ) -> Path: ...
    def materialize(
        self,
        dest_dir: str | Path,
        *,
        paths: Sequence[str] | None = None,
        link_mode: LinkMode = "auto",
        overwrite: bool = False,
    ) -> MaterializeReport: ...
    def local_files(
        self,
        *,
        link_mode: ViewLinkMode = "auto",
    ) -> LocalFileView: ...
    def diff(self, other: Commit) -> CommitDiff: ...
```

Exact contracts on `Commit`:

- `short_hash` returns `self.hash[:8]` (display-only; prefix resolution accepts
  unique 4–63 hex prefixes via `Dataset.get_commit()`).
- `get_file(path)` and `has_file(path)`: normalize `path` via
  `normalize_logical_path()`; return `None` / `False` on `TypeError`,
  `InvalidPathError`, or missing key (safe lookup).
- `read_bytes` / `read_text` / `open_file` / `download_file`: normalize `path`
  (`TypeError`/`InvalidPathError` propagate on malformed path) and raise
  `CommitFileNotFoundError(self.dataset_name, norm_path)` if absent.
- `materialize(...)` delegates to `materialize_commit(self.manifest,
  blob_store, Path(dest_dir), cache=cache, root_uri=root_uri, ...)`.
- `local_files(...)` returns `LocalFileView(self.manifest, blob_store,
  cache=cache, root_uri=root_uri, link_mode=link_mode)`.
- `diff(other)` is dataset-agnostic (pure zero-I/O comparison via
  `diff_commits(self.manifest, other.manifest)`).
- Equality compares `(self.dataset_name, self.hash)`; `__hash__` hashes
  `(self.dataset_name, self.hash)`.
- `__repr__`: truncates `self.message` to 60 characters (`preview =
  msg[:57] + "..." if len(msg) > 60 else msg`) and returns
  `f"Commit(hash={self.short_hash!r}, dataset={self.dataset_name!r},
  files={self.file_count}, message={preview!r})"` (control chars escaped via
  `{!r}`).

## Query Helpers (`kirin.query`)

Pure, side-effect-free helpers operating on `Commit` metadata and iterables:

```python
MetadataPredicate: TypeAlias = Callable[[Mapping[str, Any]], bool]

def get_metadata_value(
    metadata: Mapping[str, Any],
    key_path: str,
    default: Any = None,
) -> Any: ...

def metadata_exists(key_path: str) -> MetadataPredicate: ...
def metadata_equals(key_path: str, expected: Any) -> MetadataPredicate: ...
def metadata_in(
    key_path: str, allowed: Collection[Any]
) -> MetadataPredicate: ...
def metadata_gt(key_path: str, threshold: int | float) -> MetadataPredicate: ...
def metadata_gte(key_path: str, threshold: int | float) -> MetadataPredicate: ...
def metadata_lt(key_path: str, threshold: int | float) -> MetadataPredicate: ...
def metadata_lte(key_path: str, threshold: int | float) -> MetadataPredicate: ...

def find_commits(
    commits: Iterable[Commit],
    *,
    tags: Sequence[str] | None = None,
    metadata_filter: MetadataPredicate | None = None,
    limit: int | None = None,
) -> list[Commit]: ...
```

Type-safety & performance rules (consistent with JCS & Commit Engine LLD):

- **Eager validation at predicate construction**:
  - `key_path` must be a non-empty `str` with no empty segments (`""`,
    `"a..b"`, `".a"`, `"a."` raise `ValueError`; non-`str` raises `TypeError`).
    Segments (`tuple(key_path.split("."))`) are pre-split once at construction.
  - `metadata_equals(key_path, expected)`: validates and precomputes
    `expected_jcs = dumps_jcs(expected)` **once at construction** (raises
    `ValueError` immediately on `NaN`, non-JSON types, or out-of-range ints).
  - `metadata_in(key_path, allowed)`: rejects bare `str` or `bytes` with
    `TypeError` (prevents character iteration); materializes and precomputes
    `allowed_jcs = frozenset(dumps_jcs(v) for v in allowed)` **once at
    construction** (raises `ValueError` immediately on invalid values; safe
    against one-shot iterators).
  - `metadata_gt` / `metadata_gte` / `metadata_lt` / `metadata_lte`: reject
    `bool` or non-finite (`NaN`/`Infinity`) `threshold` at construction
    (`ValueError`).
- **Evaluation semantics**:
  - `get_metadata_value(metadata, key_path, default=None)`: traverses
    pre-split/validated segments across `Mapping` levels; returns `default` if
    any key is missing or an intermediate value is not a `Mapping`.
  - `metadata_exists(key_path)`: returns `True` iff the final key is present
    (even when its value is JSON `null` / `None`); returns `False` if missing
    or any intermediate is not a `Mapping`.
  - `metadata_equals` / `metadata_in`: compare `dumps_jcs(actual)` against
    precomputed `expected_jcs` / `allowed_jcs` (type-strict: `1 != True`,
    `0 != False`); return `False` if key is missing.
  - Numeric predicates match ONLY when the resolved value satisfies
    `type(val) in (int, float)` and `math.isfinite(val)` (explicitly rejecting
    Python `bool`).
- **`find_commits`**:
  - Validates `limit is None or (type(limit) is int and limit >= 0)`
    (`ValueError`). Returns `[]` immediately on `limit == 0`.
  - When `tags` is provided (rejecting bare `str`/`bytes` with `TypeError`),
    commit must contain **all** specified tags.
  - Stops consuming `commits` as soon as `limit` matches are collected (note:
    `limit` caps matched output, not commits scanned — non-matching queries
    scan the full iterable).
  - Exceptions raised by user `metadata_filter` or the underlying `commits`
    iterator propagate unchanged (no partial results).

## Error Handling

The API layer introduces **no new exception classes** — every error maps
cleanly to the unified `kirin.exceptions` hierarchy defined across the three
lower LLDs (plus `TypeError`/`ValueError` for invalid Python arguments):

| Condition | Call Site(s) | Exception |
| --- | --- | --- |
| Invalid `add_files` container/item type (bare `str`/`bytes`, `TextIOBase`, ML/plot object), invalid `cache` option, bare `str` in `metadata_in`/`tags`, non-`str` path/name | `Catalog`, `Dataset`, `Commit`, `kirin.query` | `TypeError` |
| Invalid `mode` in `File.open()`, empty/malformed `key_path`, `bool`/non-finite threshold or non-JSON `expected`/`allowed` in `kirin.query`, `limit < 0`, malformed commit ref (`< 4` hex chars / non-hex) | `File.open`, `Dataset`, `kirin.query` | `ValueError` |
| Invalid dataset name, logical path, empty basename, symlink/junction escape | `Catalog`, `Dataset`, `Commit`, `File.download_to` | `InvalidPathError` |
| `commit()` or `update_description()` while `is_detached` is `True` | `Dataset.commit`, `Dataset.update_description` | `DetachedHeadError` |
| `commit()` with neither `add_files` nor `remove_files` | `Dataset.commit` | `EmptyCommitError` |
| Absent dataset | `Catalog.get_dataset`, `Catalog.delete_dataset(missing_ok=False)`, `Dataset.checkout`, `Dataset.update_description`, `Dataset.iter_history`, `Dataset.history`, `Dataset.find_commits` | `DatasetNotFoundError` |
| `create_dataset(exist_ok=False)` when dataset already exists | `Catalog.create_dataset` | `DatasetAlreadyExistsError` |
| Remote `head.json` advanced concurrently since observed, or concurrent-delete race on `create_dataset(exist_ok=True)` | `Catalog.create_dataset(exist_ok=True)`, `Dataset.commit`, `Dataset.update_description`, `Catalog.gc` (Step 6) | `ConcurrentCommitError` |
| Commit ref matches zero commits, or `materialize()`/`local_files()` on empty uncommitted dataset | `Dataset.get_commit`, `Dataset.checkout`, `Dataset.compare_commits`, `Dataset.iter_history(start_ref=...)`, `Dataset.history(start_ref=...)`, `Dataset.materialize`, `Dataset.local_files` | `CommitNotFoundError` |
| Short commit prefix (4–63 hex chars) matches `>= 2` reachable commits | `Dataset.get_commit`, `Dataset.checkout`, `Dataset.compare_commits`, `Dataset.iter_history(start_ref=...)`, `Dataset.history(start_ref=...)` | `AmbiguousCommitError` |
| Missing logical path on file read/open/download or `remove_files` | `Dataset.commit(remove_files=...)`, `Commit`/`Dataset` `read_*`/`open_file`/`download_file`/`materialize(paths=...)` | `CommitFileNotFoundError` |
| Destination already exists with `overwrite=False` | `File.download_to`, `Commit.download_file`, `Dataset.download_file`, `Commit.materialize`, `Dataset.materialize` | `FileExistsError` |
| `read_bytes(max_bytes=...)` limit exceeded, or head/commit manifest exceeds write-side byte limit | `File.read_bytes`, `Commit.read_bytes`, `Dataset.read_bytes`, `Dataset.commit`, `Dataset.update_description`, `Catalog.create_dataset` | `PayloadTooLargeError` |
| SHA-256 / size mismatch, Pass-2 upload mutation, corrupt/unsupported JSON manifest, or history cycle | Any commit/blob read, `commit()`, `refresh()`, `gc()` | `IntegrityError`, `CorruptManifestError`, `UnsupportedFormatError` |
| Backend auth, config, unsupported CAS, missing remote object, or I/O errors | Any storage-backed `Catalog`/`Dataset`/`Commit`/`File` call | `StorageAuthError`, `StorageConfigError`, `StorageNotSupportedError`, `ObjectNotFoundError`, `StorageError` |
| Insecure cache root permissions/symlinks, or unsupported explicit `link_mode="reflink"` / `"hardlink"` | `Catalog`/`Dataset` init (with cache), `File.open`, `File.download_to`, `materialize()` | `CachePermissionError`, `CacheError` |

## Edge Cases

- **Implicit dataset creation on standalone `Dataset.commit()`**: Opening
  `Dataset(root, "new_ds")` performs no repository writes, and its first
  `commit()` atomically creates `head.json` (`description=""`,
  `commit_count=1`) via `put_if_absent` (raising `ConcurrentCommitError` on a
  concurrent-creator race). By contrast, `Catalog.get_dataset("new_ds")`
  requires an existing `head.json` unless `create_if_missing=True`.

- **Bare string passed to `add_files` or `metadata_in`**: Raises `TypeError`
  rather than iterating characters.
- **Sequence vs. mapping `add_files`**: Sequence form flattens local paths to
  their basename (`Path(p).name`); use the `Mapping` form or `FileAddition` for
  nested logical paths. Duplicate basenames in one sequence raise
  `InvalidPathError`.
- **Text-mode stream passed in `add_files`**: `open("a.txt")` (`TextIOBase`)
  is rejected upfront with `TypeError` before any blobs upload.
- **String values in `add_files` mapping**: `{"notes.txt": "/tmp/notes.txt"}`
  reads file `/tmp/notes.txt`; passing literal content requires `bytes`.
- **Detached checkout behavior**: `ds.checkout(ref)` pins `ref` (even if `ref`
  is currently latest), blocks `commit()` and `update_description()` with
  `DetachedHeadError`, and anchors `history()` / `iter_history()` /
  `find_commits()` to the pinned commit. `ds.checkout()` re-attaches to live
  `HEAD`.
- **Stale `Dataset` handle under concurrent writer**: Attached handles that
  have loaded `head.json` (via `Catalog.get_dataset`, `create_dataset`,
  `refresh`, `checkout(None)`, `update_description`, or `commit`) pass
  `expected_parent = _observed_head.head` automatically, triggering
  `ConcurrentCommitError` on remote advance instead of stacking silently.
- **Remotely deleted dataset on `refresh()`**: `refresh()` sets
  `_observed_head = None` (and `_active_commit = None` when attached) without
  raising `AttributeError`.
- **Side-effect-free `repr()` with zero secret leakage**: `Catalog.__repr__`,
  `Dataset.__repr__`, `Commit.__repr__`, and `File.__repr__` perform zero I/O,
  escape control characters with `{!r}`, and never expose `storage_options` or
  raw credentials.

## Dependencies

- **`kirin.storage`**: `resolve_backend`, `StorageBackend`, `ObjectInfo`,
  `ObjectVersion`, `GetResponse`, `ListDelimiterResult`, `verify_cas_support`,
  `CommitManifest`, `FileEntry`, `HeadManifest`, `DEFAULT_CHUNK_SIZE`,
  `DEFAULT_BUFFER_SIZE`, `COMMIT_MAX_BYTES`, `normalize_logical_path`,
  `validate_dataset_name`, `dumps_jcs`, `kirin.exceptions.*`.
- **`kirin.engine`**: `BlobStore`, `CommitEngine`, `GarbageCollector`,
  `FileAddition`, `CommitResult`, `CommitDiff`, `GCReport`, `UNSET`,
  `UnsetType`, `diff_commits`.
- **`kirin.cache`**: `CacheConfig`, `CacheStats`, `EvictionReport`,
  `LocalCache`, `LocalFileView`, `MaterializeReport`, `LinkMode`,
  `ViewLinkMode`, `default_cache_enabled`, `open_verified_blob`,
  `materialize_commit`, `copy_or_reflink`.
- **`loguru`**: Structured logging (no sink mutation on import).
- **Python standard library**: `collections.abc`, `contextlib`, `datetime`,
  `io`, `math`, `os`, `pathlib`, `types`, `typing`.

## Related Documents

- [High-Level Design](../../high-level-design.md)
- [Storage Backend & On-Disk Format LLD](../storage-backend/LLD.md)
- [Commit Engine & Concurrency LLD](../commit-engine/LLD.md)
- [Local Cache & File Materialization LLD](../local-cache/LLD.md)
- [Catalog & Dataset API EARS](./catalog-dataset-api-EARS.md)
- [Commit & File API EARS](./commit-file-api-EARS.md)
- [Query & Packaging EARS](./query-packaging-EARS.md)
