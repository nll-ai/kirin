# Commit Engine & Concurrency - Low-Level Design

**Created**: 2026-12-11
**HLD Link**: ../../high-level-design.md

## Overview

This document specifies Kirin's core engine layer (`kirin.engine`):

- **`BlobStore`**: streaming chunked SHA-256 hashing, deduplicated blob upload
  with Pass-2 TOCTOU verification, verified blob reads/downloads, and explicit
  opt-in unverified range reading.
- **`CommitEngine`**: dataset lifecycle (`list_datasets`, `create_dataset`,
  `update_description`, `delete_dataset`), the 3-step crash-safe commit
  protocol with optimistic CAS concurrency, CAS-verified `skip_if_no_changes`,
  short-hash resolution, cycle-safe linear history traversal, and pure commit
  diffing.
- **`GarbageCollector`**: catalog-scoped fail-closed mark-and-sweep orphan
  reclamation with backend-clock grace evaluation, pre-delete head
  revalidation, and `dry_run=True` default.

All components in `kirin.engine` depend exclusively on the pure-Python
`kirin.storage` contracts defined in the
[Storage Backend LLD](../storage-backend/LLD.md) and never import `obstore`.

## Context

Per the [High-Level Design](../../high-level-design.md) and
[Storage Backend LLD](../storage-backend/LLD.md):

- Commits execute in 3 crash-safe steps: upload missing blobs with Pass-2
  re-hashing, write an immutable JCS-hashed commit manifest, and CAS-swap
  `head.json` (HLD Layout & Decision 2).
- `CommitEngine` MUST always obtain `head.json`'s `ObjectVersion` from
  `backend.get_bytes()` (or prior `put_if_absent`/`put_if_match`), never from
  `backend.head()`, so `LocalStore` always enforces ABA-proof digest checking.
- Logical file paths must pass `normalize_logical_path()` and enforce
  case-folded NFC uniqueness and case-folded segment-prefix separation across
  the entire commit snapshot (HLD Decision 3).
- Full blob reads and downloads verify SHA-256 and byte length before exposing
  or atomically renaming files; remote `open_reader()` is explicitly opt-in
  unverified streaming (HLD Decision 4).
- Catalog GC requires write quiescence, defaults to `dry_run=True`, lists
  `blobs/` before `datasets/`, and evaluates its grace window strictly against
  backend `ObjectInfo.last_modified` timestamps (HLD Decision 6).

## Component Architecture

```text
┌───────────────────────────────────────────────────────────────────┐
│  Callers: Public Python API (Catalog, Dataset, Commit, File)      │
└───────────────────────────────┬───────────────────────────────────┘
                                │
┌───────────────────────────────▼───────────────────────────────────┐
│  kirin.engine (pure Python — zero obstore imports)                │
│  ┌──────────────────┐  ┌──────────────────┐  ┌─────────────────┐  │
│  │ blobs.py         │  │ commits.py       │  │ gc.py           │  │
│  │ - BlobStore      │  │ - CommitEngine   │  │ - Garbage       │  │
│  │ - FileAddition   │  │ - CommitCache    │  │   Collector     │  │
│  │ - BlobRef        │  │   (optional hook)│  │ - GCReport      │  │
│  │ - Pass-2 verify  │  │ - diff_commits() │  │ - backend clock │  │
│  └────────┬─────────┘  └────────┬─────────┘  └────────┬────────┘  │
└───────────┼─────────────────────┼─────────────────────┼───────────┘
            │                     │                     │
┌───────────▼─────────────────────▼─────────────────────▼───────────┐
│  kirin.storage (StorageBackend, layout, manifests, canonical_json)│
└───────────────────────────────────────────────────────────────────┘
```

## Data Models (`kirin.engine.types`)

All engine value objects are frozen dataclasses:

### `FileAddition`

Input descriptor passed to `CommitEngine.commit()` for one file being added or
updated.

| Field | Type | Description |
| --- | --- | --- |
| `logical_path` | `str` | Target path inside commit (validated via `normalize_logical_path`) |
| `source` | `Path \| bytes \| BinaryIO` | Local regular file path, raw bytes, or binary stream |
| `content_type` | `str \| None` | Optional MIME type (`<= 255` ASCII chars, `type/subtype`, no control/CR/LF/bidi); if `None`, guessed from normalized `logical_path` via `mimetypes.guess_type`. Any future HTTP serving layer must treat `content_type` as untrusted (`Content-Disposition: attachment`). |
| `metadata` | `Mapping[str, Any]` | Optional per-file JSON-serializable metadata (defaults to empty mapping) |

### `BlobRef`

Result of storing a single blob via `BlobStore.put_blob()`.

| Field | Type | Description |
| --- | --- | --- |
| `hash` | `str` | 64-char lowercase hex SHA-256 of raw bytes |
| `size` | `int` | Exact byte count (`>= 0`) |
| `deduplicated` | `bool` | `True` if blob already existed in storage and upload was skipped |

### `CommitResult`

Returned by `CommitEngine.commit()`.

| Field | Type | Description |
| --- | --- | --- |
| `manifest` | `CommitManifest` | Committed (or unchanged parent, when skipped) deeply frozen verified manifest |
| `head` | `HeadManifest` | Authoritative `HeadManifest` after Step 3 CAS swap (or unchanged `head` when `skipped=True`) |
| `skipped` | `bool` | `True` iff `skip_if_no_changes=True` matched parent snapshot and head CAS revalidation succeeded |
| `uploaded_blobs` | `int` | Number of blobs newly uploaded during Step 1 (normally `0` when `skipped=True` because matching parent blobs are already present) |
| `deduplicated_blobs` | `int` | Number of added files whose blob already existed in storage during Step 1 |

### `CommitDiff`

Pure value object returned by `diff_commits(older, newer)`. All file mappings
are sorted by logical path and deeply immutable (`MappingProxyType`).

| Field | Type | Description |
| --- | --- | --- |
| `older_hash` | `str` | Hash of the baseline commit |
| `newer_hash` | `str` | Hash of the comparison commit |
| `added_files` | `Mapping[str, FileEntry]` | Sorted logical paths present only in `newer` |
| `removed_files` | `Mapping[str, FileEntry]` | Sorted logical paths present only in `older` |
| `modified_files` | `Mapping[str, tuple[FileEntry, FileEntry]]` | Sorted paths in both where `dumps_jcs(file_entry_to_payload(...))` differs: `(older_entry, newer_entry)` |
| `unchanged_files` | `tuple[str, ...]` | Sorted logical paths with identical canonical `FileEntry` payloads |
| `added_tags` | `tuple[str, ...]` | Tags in `newer` but not `older` (order preserved) |
| `removed_tags` | `tuple[str, ...]` | Tags in `older` but not `newer` (order preserved) |
| `metadata_added` | `Mapping[str, Any]` | Top-level metadata keys added in `newer` (sorted keys) |
| `metadata_removed` | `Mapping[str, Any]` | Top-level metadata keys removed from `older` (sorted keys) |
| `metadata_changed` | `Mapping[str, tuple[Any, Any]]` | Top-level metadata keys where `dumps_jcs(old) != dumps_jcs(new)` (sorted keys) |

### `GCReport`

Returned by `GarbageCollector.collect()`.

| Field | Type | Description |
| --- | --- | --- |
| `dry_run` | `bool` | The passed-in `dry_run` flag (`True` = no objects deleted) |
| `reference_time` | `datetime` | UTC reference timestamp used to compute `cutoff_time` |
| `clock_source` | `Literal["backend_probe", "local_clock_fallback"]` | Provenance of `reference_time` |
| `cutoff_time` | `datetime` | `reference_time - older_than` |
| `scanned_datasets` | `int` | Number of valid dataset namespaces inspected |
| `scanned_commits` | `int` | Total commit manifests inspected across all datasets |
| `scanned_blobs` | `int` | Total valid blob objects listed under `blobs/` |
| `live_blobs` | `int` | Number of blobs marked reachable or protected by grace/preserved commits |
| `orphan_blobs` | `tuple[str, ...]` | Sorted SHA-256 hex hashes deleted (or eligible if `dry_run=True`) |
| `skipped_grace_blobs` | `tuple[str, ...]` | Sorted unreferenced blob SHA-256 hashes preserved because `last_modified > cutoff_time` |
| `orphan_commits` | `tuple[str, ...]` | Sorted storage keys (`datasets/<name>/commits/<hash>.json`) of unreachable commit manifests older than `cutoff_time` eligible for deletion (empty when `delete_orphan_commits=False`) |
| `reclaimable_bytes` | `int` | Sum of byte sizes of `orphan_blobs` and `orphan_commits` (`orphan_commits` included only when `delete_orphan_commits=True`) |

### Optional `CommitCache` Hook (`kirin.engine.commits`)

To let the Local Cache layer plug into `CommitEngine` without circular imports:

```python
class CommitCache(Protocol):
    def get_commit(
        self,
        root_uri: str,
        dataset_name: str,
        commit_hash: str,
    ) -> CommitManifest | None:
        """Return a previously verified deeply frozen CommitManifest, or None.

        Trust boundary: CommitCache is a trusted in-process component. Disk-
        backed implementations (Local Cache LLD) MUST verify every cached
        commit read from disk via parse_commit_manifest(...,
        dataset_name=dataset_name, expected_hash=commit_hash) before returning.
        """
        ...

    def put_commit(
        self,
        root_uri: str,
        dataset_name: str,
        raw_bytes: bytes,
        manifest: CommitManifest,
    ) -> None:
        """Best-effort cache population after a verified read or write."""
        ...
```

Cache read/write failures in `CommitCache` are logged via `logger.warning` and
never fail a commit or read operation (engine falls back to `StorageBackend`).

## `BlobStore` Design (`kirin.engine.blobs`)

```python
class BlobStore:
    def __init__(
        self,
        backend: StorageBackend,
        *,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
    ) -> None: ...

    @property
    def chunk_size(self) -> int: ...

    def put_blob(
        self,
        source: Path | bytes | BinaryIO,
        *,
        max_spool_bytes: int | None = None,
    ) -> BlobRef: ...

    def iter_verified_chunks(
        self,
        expected_hash: str,
        expected_size: int,
        *,
        chunk_size: int | None = None,
    ) -> AbstractContextManager[Iterator[bytes]]: ...

    def read_verified_bytes(
        self,
        expected_hash: str,
        expected_size: int,
        *,
        max_bytes: int | None = None,
    ) -> bytes: ...

    def download_verified(
        self,
        expected_hash: str,
        expected_size: int,
        dest_path: Path,
        *,
        overwrite: bool = False,
    ) -> Path: ...

    def open_unverified_reader(
        self,
        expected_hash: str,
        expected_size: int,
        *,
        buffer_size: int = DEFAULT_BUFFER_SIZE,
    ) -> AbstractContextManager[BinaryIO]: ...
```

### Upload & Pass-2 TOCTOU Verification (`put_blob`)

`BlobStore` is stateless over its `StorageBackend` and safe for concurrent
calls across threads. `BlobStore.__init__` validates `type(chunk_size) is int
and 1 <= chunk_size <= MAX_CHUNK_SIZE` (`ValueError` otherwise). `put_blob`
validates `max_spool_bytes is None or (type(max_spool_bytes) is int and
max_spool_bytes >= 1)` (`ValueError`), rejects unsupported `source` types
(including `str` or `io.TextIOBase`) with `TypeError`, and handles three source
kinds:

1. **`bytes` source**:
   - Compute `expected_hash = sha256(source).hexdigest()` and
     `expected_size = len(source)`; `key = blob_key(expected_hash)`.
   - Deduplication check via `backend.head(key)`:
     - If found: verify `info.size == expected_size` (else raise
       `IntegrityError` — detects truncated/corrupt existing blob) and return
       `BlobRef(expected_hash, expected_size, deduplicated=True)`.
     - If `ObjectNotFoundError`: call `backend.put_if_absent(key, source)`.
     - If `ObjectAlreadyExistsError` (concurrent upload race): call
       `backend.head(key)`, verify `info.size == expected_size` (else raise
       `IntegrityError`), and return `BlobRef(..., deduplicated=True)`.
2. **`Path` source (local file)**:
   - Open **one** binary file descriptor without blocking on FIFOs:
     - POSIX: `raw_fd = os.open(source, os.O_RDONLY | os.O_NONBLOCK |
       os.O_CLOEXEC)` (translating `IsADirectoryError` and `ENXIO`/`EOPNOTSUPP`
       to `InvalidPathError`; preserving `FileNotFoundError` and
       `PermissionError`), immediately wrapped in `with os.fdopen(raw_fd, "rb")
       as fh:` so the descriptor is **always closed** on every branch (dedup
       hit, Pass-2 success, `ObjectAlreadyExistsError`, or any exception).
       Inside the `with` block, verify `stat.S_ISREG(os.fstat(fh.fileno()).st_mode)`
       (else raise `InvalidPathError`), then clear `O_NONBLOCK` on
       `fh.fileno()` via `fcntl.fcntl`.
     - Windows: call `st = os.stat(source)` first (rejecting non-`S_ISREG` with
       `InvalidPathError`), open inside `with open(source, "rb") as fh:`, and
       re-verify `stat.S_ISREG(os.fstat(fh.fileno()).st_mode)`.
     - (Symlinks to regular files are followed as standard user inputs;
       symlinks inside the repository root remain blocked by
       `LocalSymlinkGuard`.)
   - **Pass 1 (hash + size)**: stream from `fh` in `self.chunk_size` chunks,
     updating `hashlib.sha256()` and `expected_size`.
   - **Deduplication check**: call `backend.head(blob_key(expected_hash))`:
     - If found: verify `info.size == expected_size` (else `IntegrityError`),
       return `BlobRef(..., deduplicated=True)`.
   - **Pass 2 (verified streaming upload)**:
     - Seek `fh` back to offset `0`.
     - Pass a verifying generator to
       `backend.put_if_absent(key, verifying_iter(), chunk_size=self.chunk_size)`:
       - Reads chunks, updates `pass2_hasher` and `pass2_bytes`.
       - Immediately raises `IntegrityError` if `pass2_bytes > expected_size`
         (aborts early if the source file grew instead of streaming unbounded
         bytes).
       - At EOF, **before returning (`StopIteration`)**, verifies
         `pass2_bytes == expected_size` and
         `pass2_hasher.hexdigest() == expected_hash`; raises `IntegrityError`
         on mismatch.
       - Per the `StorageBackend.put_if_absent()` abort-on-exception contract,
         any exception raised inside the generator aborts the upload without
         publishing `key`.
     - If `ObjectAlreadyExistsError` is raised (concurrent uploader won): check
       `backend.head(key)` and verify `info.size == expected_size` (else
       `IntegrityError`), returning `BlobRef(..., deduplicated=True)`.
3. **`BinaryIO` source**:
   - If `source.seekable()`: record `start_pos = source.tell()`, hash from
     `start_pos` to EOF in Pass 1, check dedup, then seek back to `start_pos`
     for Pass 2 with the same verifying generator.
   - If not `source.seekable()` (e.g. pipe or HTTP stream): spool inside
     `with tempfile.TemporaryFile() as spool:` (`0o600`, unlinked immediately on
     POSIX) while computing Pass-1 SHA-256 and `expected_size` (raising
     `PayloadTooLargeError` if `max_spool_bytes is not None` and bytes exceed
     `max_spool_bytes`), then run dedup check and Pass-2 upload from `spool`.

**Deduplication trust tradeoff**: The dedup check verifies `info.size ==
expected_size` (O(1) `HEAD`) rather than re-downloading existing blobs on every
commit. Same-size tampering of an already-stored blob requires direct storage
write access (outside the trust boundary) and is caught on read by mandatory
SHA-256 verification. Cloud deployments must run `verify_cas_support(backend)`
(including abort-on-iterator-exception) in integration tests before production
use.

### Verified Reads & Downloads

- **Input validation**: Every read method validates
  `validate_sha256(expected_hash)` and `type(expected_size) is int and
  expected_size >= 0` (`ValueError` otherwise).
- **`iter_verified_chunks`**:
  - Opens `backend.get_stream(blob_key(expected_hash), chunk_size=...)`.
  - Updates `hashlib.sha256()` and `bytes_read` on each yielded chunk
    (handling arbitrary chunk sizes).
  - Raises `IntegrityError` immediately if `bytes_read > expected_size`.
  - At EOF, verifies `bytes_read == expected_size` and
    `hasher.hexdigest() == expected_hash`, raising `IntegrityError` on
    mismatch.
  - **Streaming trust boundary**: Because chunks are yielded incrementally,
    callers requiring verified-before-use bytes MUST stage to memory
    (`read_verified_bytes`) or a temporary file (`download_verified`,
    `LocalCache`) and expose bytes only after iteration completes without
    `IntegrityError`.
- **`read_verified_bytes`**:
  - Validates `max_bytes is None or (type(max_bytes) is int and max_bytes >= 1)`
    (`ValueError`).
  - Fails fast with `PayloadTooLargeError` if `max_bytes is not None and
    expected_size > max_bytes`.
  - Buffers chunks from `iter_verified_chunks` (never returning bytes unless
    full EOF digest + length checks succeed).
- **`download_verified`**:
  - Rejects `dest_path` if `os.path.islink(dest_path)` is `True` or if any
    newly created parent directory component is a symlink (`InvalidPathError`).
    (Existing OS ancestor symlinks such as `/var -> /private/var` on macOS are
    resolved via `dest_path.parent.resolve()` before staging; full root-scoped
    symlink containment for multi-file checkouts is enforced by `LocalCache`
    materialization.)
  - If `not overwrite` and `os.path.lexists(dest_path)`: raises
    `FileExistsError`.
  - Creates missing parent directories, opens a sibling temp file in
    `dest_path.parent` (`tempfile.NamedTemporaryFile(dir=dest_path.parent,
    prefix=".kirin-dl-", delete=False)` with mode `0o600`), streams all chunks
    from `iter_verified_chunks`, flushes, closes, and publishes `dest_path`:
    - When `overwrite=True`: `os.replace(tmp_path, dest_path)`.
    - When `overwrite=False`:
      - POSIX: `os.link(tmp_path, dest_path)` followed by
        `os.unlink(tmp_path)` (atomic no-clobber; raises `FileExistsError` on
        race). On filesystems lacking hardlinks (`EXDEV`/`EPERM`/`ENOTSUP`),
        document residual race or use `renameat2(RENAME_NOREPLACE)` where
        available.
      - Windows: `os.rename(tmp_path, dest_path)` (fails atomically with
        `FileExistsError` if `dest_path` already exists).
  - In `finally`, always unlinks `tmp_path` if it still exists (e.g., on
    `IntegrityError` or I/O failure) so corrupted partial files never land at
    `dest_path`.
- **`open_unverified_reader`**:
  - Wraps `backend.open_reader(blob_key(expected_hash),
    buffer_size=buffer_size, size=expected_size)`.
  - Explicitly unverified (partial range reads cannot verify full-blob
    SHA-256); intended only for opt-in remote random access.

## `CommitEngine` Design (`kirin.engine.commits`)

```python
class UnsetType:
    """Sentinel type indicating an omitted optional parameter."""

UNSET = UnsetType()

class CommitEngine:
    """Stateless over its thread-safe StorageBackend, BlobStore, and optional
    CommitCache; safe for concurrent calls across threads.
    """

    def __init__(
        self,
        backend: StorageBackend,
        blob_store: BlobStore | None = None,
        commit_cache: CommitCache | None = None,
        *,
        max_manifest_bytes: int = COMMIT_MAX_BYTES,
    ) -> None:
        """If blob_store is None, constructs BlobStore(backend)."""
        ...

    @property
    def backend(self) -> StorageBackend: ...

    @property
    def blob_store(self) -> BlobStore: ...

    @property
    def max_manifest_bytes(self) -> int: ...

    def list_datasets(self) -> list[str]: ...
    def dataset_exists(self, dataset_name: str) -> bool: ...
    def read_head(
        self, dataset_name: str
    ) -> tuple[HeadManifest, ObjectVersion] | None: ...
    def create_dataset(
        self,
        dataset_name: str,
        description: str = "",
        *,
        exist_ok: bool = False,
    ) -> HeadManifest: ...
    def update_description(
        self, dataset_name: str, description: str
    ) -> HeadManifest: ...
    def delete_dataset(
        self, dataset_name: str, *, missing_ok: bool = False
    ) -> None: ...

    def commit(
        self,
        dataset_name: str,
        message: str,
        *,
        add_files: Sequence[FileAddition] = (),
        remove_files: Sequence[str] = (),
        metadata: Mapping[str, Any] | None = None,
        tags: Sequence[str] = (),
        expected_parent: str | None | UnsetType = UNSET,
        skip_if_no_changes: bool = False,
    ) -> CommitResult: ...

    def get_commit(
        self, dataset_name: str, commit_ref: str
    ) -> CommitManifest: ...
    def resolve_commit_ref(
        self, dataset_name: str, commit_ref: str
    ) -> str: ...
    def iter_history(
        self,
        dataset_name: str,
        *,
        start_ref: str | None = None,
        limit: int | None = None,
    ) -> Iterator[CommitManifest]: ...
```

### Dataset Lifecycle Semantics

- **`list_datasets()`**:
  1. Calls `backend.list_with_delimiter(datasets_prefix())`.
  2. For each prefix in `result.common_prefixes`, extracts the trailing segment
     after `datasets/`.
  3. Validates via `validate_dataset_name()`; logs
     `logger.warning("Skipping invalid dataset prefix: {!r}", segment)` and
     skips unrecognized directory names.
  4. Filters to datasets where `backend.exists(head_key(name))` is `True`
     (O(N) HEAD requests on cloud stores; eliminates empty leftover dirs on
     `LocalStore` and crashed initial commits with no `head.json`).
  5. Returns `sorted(valid_names)`.
- **`dataset_exists(dataset_name)`**: validates `dataset_name` via
  `validate_dataset_name()` and returns `backend.exists(head_key(dataset_name))`.
- **`read_head(dataset_name)`**:
  - Validates `dataset_name`.
  - Calls `backend.get_bytes(head_key(dataset_name), max_bytes=HEAD_MAX_BYTES)`.
  - Returns `None` on `ObjectNotFoundError`.
  - Maps `PayloadTooLargeError` -> `CorruptManifestError`.
  - Returns `(parse_head_manifest(resp.data, dataset_name=dataset_name),
    resp.info.version)`.
- **`create_dataset(dataset_name, description="", *, exist_ok=False,
  seed_readme=True)`**:
  - Validates `dataset_name` and `description` (`type(description) is str`,
    strict UTF-8, no `{"Cc", "Cf", "Cs"}` except `\n` and `\t` -> `ValueError`).
  - Serializes `HeadManifest(format_version=1, dataset_name=dataset_name,
    description=description, head=None, commit_count=0, updated_at=utc_now())`
    via `serialize_head_manifest()` (raises `PayloadTooLargeError` if
    `> HEAD_MAX_BYTES`).
  - Writes via `backend.put_if_absent(head_key(dataset_name), raw)`.
  - On `ObjectAlreadyExistsError`:
    - If `not exist_ok`: raises `DatasetAlreadyExistsError(dataset_name)`.
    - If `exist_ok`: reads and returns current head via `read_head()` (if
      deleted concurrently in between, raises `ConcurrentCommitError`). Never
      seeds a README into an already-existing dataset.
  - **Seeded README** (`seed_readme=True`, the default): after `head.json` is
    written for a *new* dataset, immediately runs `commit(dataset_name,
    "Initialize dataset README", add_files=[FileAddition("README.md",
    render_seed_readme(dataset_name, description), content_type=
    "text/markdown")], tags=["init"], expected_parent=None)` and returns the
    resulting `HeadManifest`. `render_seed_readme` emits `# <name>`, the
    description (when non-blank), and `## Why this dataset exists` /
    `## How to use it` placeholder sections. With `seed_readme=False`, returns
    the empty `HeadManifest` (`head=None`, `commit_count=0`) directly.
  - **Crash safety**: a crash between the `head.json` write and the seed
    commit leaves a valid empty dataset (the pre-seed state); the next
    `commit()` on it behaves as a normal first commit.
  - **Design intent**: the README is an ordinary versioned file with no engine
    magic. Agents and callers rewrite it wholesale (via `commit(add_files=
    {"README.md": ...})`) whenever their understanding of the dataset changes;
    every rewrite is a commit and all prior versions remain in history.
- **`update_description(dataset_name, description)`**:
  - Validates `dataset_name` and `description` (same rules as
    `create_dataset`).
  - Reads `(head, version) = read_head(dataset_name)`; raises
    `DatasetNotFoundError` if `None`.
  - Builds updated `HeadManifest` keeping `head=head.head` and
    `commit_count=head.commit_count`, setting `description` and
    `updated_at=utc_now()`.
  - Serializes via `serialize_head_manifest()` and swaps via
    `backend.put_if_match(head_key(dataset_name), raw, version)`.
  - Maps `PreconditionFailedError` -> `ConcurrentCommitError`.
- **`delete_dataset(dataset_name, *, missing_ok=False)`**:
  - Validates `dataset_name`.
  - Deletes `head.json` **first**: calls
    `backend.delete(head_key(dataset_name), missing_ok=missing_ok)` (mapping
    `ObjectNotFoundError` -> `DatasetNotFoundError` when `not missing_ok`).
    Deleting `head.json` first atomically removes the dataset from
    `list_datasets()` and forces any in-flight `put_if_match()` to fail with
    `PreconditionFailedError`.
  - Lists remaining objects under `commits_prefix(dataset_name)` via
    `backend.list_prefix()` and removes them via `backend.delete_many(...,
    missing_ok=True)`.
  - Does **not** delete shared blobs under `blobs/`; blobs are reclaimed later
    by `GarbageCollector.collect()`.

### 3-Step Crash-Safe Commit Protocol (`commit`)

```text
Validate inputs (fail fast before any I/O)
  │
  ▼
Read head.json via get_bytes() -> (head_manifest, head_version, raw_head_bytes) | None
  │  └─ Check expected_parent (if set) -> ConcurrentCommitError on mismatch
  │  └─ Load verified parent CommitManifest (if head != None)
  ▼
Apply remove_files (must exist in parent) + sequential path-collision precheck
  │
  ▼
Step 1: BlobStore.put_blob() for each FileAddition (dedup + Pass-2 verify)
  │  └─ If skip_if_no_changes and canonical file snapshot == parent:
  │       CAS-revalidate head.json via put_if_match(raw_head_bytes, head_version)
  │       ├─ succeeds -> return skipped CommitResult
  │       └─ PreconditionFailedError -> raise ConcurrentCommitError
  ▼
Step 2: Compute RFC 8785 JCS commit_hash; put_if_absent(commits/<hash>.json)
  │  └─ On ObjectAlreadyExistsError: read & verify existing manifest matches
  ▼
Step 3: CAS swap head.json
  │  ├─ head.json existed: put_if_match(head.json, new_head, head_version)
  │  │    └─ PreconditionFailedError -> ConcurrentCommitError
  │  └─ no head.json yet: put_if_absent(head.json, new_head)
  │       └─ ObjectAlreadyExistsError -> ConcurrentCommitError
  ▼
Best-effort CommitCache.put_commit() -> return CommitResult
```

Detailed rules enforced by `commit()`:

1. **Upfront input validation (zero I/O before passing)**:
   - Validate `dataset_name` via `validate_dataset_name()`.
   - Validate `message`: `type(message) is str`, `message.strip() != ""`,
     strict UTF-8, `len(message.encode("utf-8")) <= MESSAGE_MAX_BYTES`, no
     `{"Cc", "Cf", "Cs"}` except `\n` and `\t` (else `ValueError`).
   - Require `bool(add_files) or bool(remove_files)` (else `EmptyCommitError`).
   - Normalize every `FileAddition.logical_path` -> `normalized_adds` and every
     `remove_files` entry -> `normalized_removes` via
     `normalize_logical_path()`.
   - Reject duplicate case-folded paths within `normalized_adds`
     (`InvalidPathError`), duplicate exact paths within `normalized_removes`
     (`InvalidPathError`), and exact-path overlap between `normalized_adds` and
     `normalized_removes` (`ValueError`). (Case-only overlap such as removing
     `raw/data.csv` and adding `raw/Data.csv` IS permitted because Rule 2
     applies removals before checking additions.)
   - Validate every `FileAddition.content_type` (when not `None`): `type(v) is
     str`, ASCII `<= 255` chars, valid `type/subtype` token syntax before
     optional `;` parameters, no control/CR/LF/bidi chars (else `ValueError`).
   - Validate `tags`: every tag must be a non-empty `str` passing strict UTF-8
     and no `{"Cc", "Cf", "Cs"}` control/bidi characters (else `ValueError`);
     deduplicate tags preserving first-seen order.
   - Validate commit `metadata` (if not `None`) and every
     `FileAddition.metadata`:
     - Must be a `Mapping` with `str` keys passing `dumps_jcs()` rules (finite
       numbers, safe ints in `[-(2**53 - 1), 2**53 - 1]`, valid JSON types).
     - Enforce exact document nesting depth before uploads (root commit
       document = depth `1`, `max_depth = 32`):
       - Commit-level `metadata` embeds at offset `1` (document depth `2` for
         the `metadata` dict itself) -> call `dumps_jcs(metadata, max_depth=31)`
         (else `ValueError`).
       - Each `FileAddition.metadata` embeds at offset `3` (`root` -> `files`
         -> `<path>` -> `metadata`, document depth `4`) -> call
         `dumps_jcs(addition.metadata, max_depth=29)` (else `ValueError`).
   - If `expected_parent is not UNSET` and `expected_parent is not None`:
     validate via `validate_sha256(expected_parent)`.
2. **Parent state & sequential path-collision precheck**:
   - Read raw `head.json` directly via `backend.get_bytes(head_key(dataset_name),
     max_bytes=HEAD_MAX_BYTES)` (keeping `raw_head_bytes = resp.data` alongside
     `head = parse_head_manifest(...)` and `head_version = resp.info.version`;
     `ObjectNotFoundError` -> `head_exists = False`; `PayloadTooLargeError` ->
     `CorruptManifestError`).
   - Determine `parent_hash`, `prior_count`, `prior_desc`:
     - If `not head_exists`: `parent_hash = None`, `prior_count = 0`,
       `prior_desc = ""`.
     - Else: `parent_hash = head.head`, `prior_count = head.commit_count`,
       `prior_desc = head.description`.
   - If `expected_parent is not UNSET and parent_hash != expected_parent`:
     raise `ConcurrentCommitError(dataset_name, expected_parent=expected_parent)`.
   - If `parent_hash is not None`: load verified parent via
     `get_commit(dataset_name, parent_hash)` (translating `CommitNotFoundError`
     on a live `head.head` to `CorruptManifestError`); initialize
     `next_files = dict(parent.files)`. Else `next_files = {}`.
   - For each `rm_path` in `normalized_removes`: if `rm_path not in
     next_files`, raise `CommitFileNotFoundError(dataset_name, rm_path)`;
     otherwise delete `next_files[rm_path]`.
   - **Sequential pre-upload cross-file collision check**: maintain
     `candidate_keys = set(next_files.keys())` and apply each `norm_path` from
     `normalized_adds` **sequentially**:
     - If `norm_path` is already in `candidate_keys`: exact-case replacement
       (valid).
     - Else: verify `norm_path.casefold()` matches no existing key in
       `candidate_keys` and that `norm_path`'s case-folded segments are neither
       a strict prefix nor a strict extension of any key in `candidate_keys`
       (catches both existing-vs-added AND added-vs-added collisions such as
       `add_files=[Data, data/x.csv]` before uploading a single byte; raises
       `InvalidPathError`). Add `norm_path` to `candidate_keys`.
3. **Step 1 — Upload blobs & CAS-verified `skip_if_no_changes` short-circuit**:
   - For each `(norm_path, addition)`:
     - Call `blob_ref = self.blob_store.put_blob(addition.source)`.
     - Determine `content_type`: use `addition.content_type` if provided, else
       `mimetypes.guess_type(norm_path, strict=False)[0]` (validated against
       the `content_type` rule if non-`None`).
     - Store `FileEntry(hash=blob_ref.hash, size=blob_ref.size,
       content_type=content_type, metadata=freeze_json_value(dict(addition.metadata)))`
       at `next_files[norm_path]`.
   - **No-op check (`skip_if_no_changes=True`)**:
     - When `skip_if_no_changes=True` and `parent_hash is not None`: compare
       canonical JCS bytes of the file snapshots (eliminates Python `1 == True`
       type confusion and matches `compute_commit_hash` provably):
       `dumps_jcs({p: file_entry_to_payload(e) for p, e in next_files.items()})
       == dumps_jcs({p: file_entry_to_payload(e) for p, e in parent.files.items()})`.
     - If equal, prove `head.json` has not advanced concurrently via an atomic
       CAS revalidation:
       `backend.put_if_match(head_key(dataset_name), raw_head_bytes, head_version)`.
       - On success: return `CommitResult(manifest=parent, head=head,
         skipped=True, uploaded_blobs=..., deduplicated_blobs=...)` without
         writing a commit manifest.
       - On `PreconditionFailedError`: raise `ConcurrentCommitError(dataset_name,
         expected_parent=parent_hash)` (caller reloads the new head and
         re-evaluates).
     - Documented semantics: `skip_if_no_changes` compares the canonical file
       snapshot only, not `message`, `tags`, or commit-level `metadata`.
4. **Step 2 — Write immutable commit manifest**:
   - Capture `now_utc = utc_now()`.
   - Construct provisional `CommitManifest` (or payload without `"hash"` via
     `commit_manifest_to_payload(..., include_hash=False)`), compute
     `commit_hash = compute_commit_hash(payload_without_hash)`, construct final
     deeply frozen `CommitManifest(format_version=1, dataset_name=dataset_name,
     hash=commit_hash, parent_hash=parent_hash, message=message,
     timestamp=now_utc, tags=tuple(deduped_tags),
     metadata=freeze_json_value(dict(metadata or {})),
     files=MappingProxyType(next_files))`.
   - Encode via `serialize_commit_manifest(manifest,
     max_bytes=self.max_manifest_bytes)` (enforcing `max_depth <= 32` and
     `max_bytes`).
   - Call `backend.put_if_absent(commit_key(dataset_name, commit_hash),
     manifest_bytes)`.
   - If `ObjectAlreadyExistsError`: read `commit_key(dataset_name, commit_hash)`
     via `get_bytes(max_bytes=self.max_manifest_bytes)` and verify via
     `parse_commit_manifest(..., dataset_name=dataset_name,
     expected_hash=commit_hash)` (idempotent retry — any tamper raises
     `IntegrityError`).
5. **Step 3 — Atomic CAS update of `head.json`**:
   - Construct `new_head = HeadManifest(format_version=1,
     dataset_name=dataset_name, description=prior_desc, head=commit_hash,
     commit_count=prior_count + 1, updated_at=now_utc)`.
   - Encode via `serialize_head_manifest(new_head)`.
   - If `head_exists`: call `backend.put_if_match(head_key(dataset_name),
     head_bytes, head_version)`, translating `PreconditionFailedError` ->
     `ConcurrentCommitError`.
   - Else: call `backend.put_if_absent(head_key(dataset_name), head_bytes)`,
     translating `ObjectAlreadyExistsError` -> `ConcurrentCommitError`.
   - Populate `commit_cache.put_commit(...)` best-effort and return
     `CommitResult(manifest=manifest, head=new_head, skipped=False,
     uploaded_blobs=..., deduplicated_blobs=...)`.
6. **Crash-safety table**:

| Failure Point | Repository State | Recovery |
| --- | --- | --- |
| Fail during Step 1 (network / `IntegrityError`) | No commit manifest, `head.json` untouched; any uploaded blobs remain harmlessly unreferenced | Retry commit; `GarbageCollector` reclaims unused blobs |
| Fail after Step 2, before Step 3 | Unreachable commit manifest exists; `head.json` still points to prior valid commit | Retry commit; `GarbageCollector` reclaims orphan manifest |
| Conflict at Step 3 or `skip_if_no_changes` CAS check (`ConcurrentCommitError`) | Winner's commit is live; loser's manifest (if written) is unreferenced | Caller reloads latest state and decides whether to re-apply |

### Commit Lookup, Short-Hash Resolution, and History Traversal

Internal verified fetch helper `load_verified_commit(dataset_name, commit_hash)`:

1. If `self.commit_cache` is set, call
   `self.commit_cache.get_commit(backend.root_uri, dataset_name, commit_hash)`;
   return on hit.
2. Call `backend.get_bytes(commit_key(dataset_name, commit_hash),
   max_bytes=self.max_manifest_bytes)` (mapping `PayloadTooLargeError` ->
   `CorruptManifestError`; propagating `ObjectNotFoundError` to caller for
   context-specific translation).
3. Validate via `parse_commit_manifest(resp.data, dataset_name=dataset_name,
   expected_hash=commit_hash)`.
4. Call `self.commit_cache.put_commit(...)` best-effort and return manifest.

Public lookup & traversal methods:

- **`resolve_commit_ref(dataset_name, commit_ref) -> str`**:
  - Validates `dataset_name`.
  - Validates `commit_ref` via `re.fullmatch(r"[0-9a-f]{4,64}", commit_ref)`;
    invalid syntax raises `ValueError`.
  - **Full 64-char hash**: returns `commit_ref` directly (O(1)).
  - **Short prefix (4–63 chars)**: walks **reachable** history from `head.json`
    via `iter_history(dataset_name)` (O(N) commits on cold cache; fast on warm
    `CommitCache`; future SQLite index tracked in GitHub issue #70) and
    collects all reachable commit hashes starting with `commit_ref`:
    - `0` matches -> `CommitNotFoundError(dataset_name, commit_ref)`.
    - `1` match -> returns that full 64-char hash.
    - `>= 2` matches -> `AmbiguousCommitError(commit_ref, tuple(matches))`.
- **`get_commit(dataset_name, commit_ref) -> CommitManifest`**:
  - Resolves `full_hash = resolve_commit_ref(dataset_name, commit_ref)`.
  - Calls `load_verified_commit(dataset_name, full_hash)`, translating
    `ObjectNotFoundError` -> `CommitNotFoundError(dataset_name, full_hash)`.
- **`iter_history(dataset_name, *, start_ref=None, limit=None)`**:
  - Validates `dataset_name`, validates `limit is None or (type(limit) is int
    and limit >= 0)` (else `ValueError`), and resolves the starting hash
    **eagerly at call time** (before returning the generator so `limit=0` on a
    nonexistent dataset still raises `DatasetNotFoundError`):
    - If `start_ref is None`: reads `head.json`; if `None` (dataset does not
      exist), raises `DatasetNotFoundError(dataset_name)`; if `head.head is
      None` (empty dataset) or `limit == 0`, returns empty iterator; else
      starts at `head.head` (`started_from_head = True`).
    - If `start_ref is not None`: resolves via `resolve_commit_ref()`; if
      `limit == 0`, returns empty iterator (`started_from_head = False`).
  - Walks `parent_hash` links tracking `visited: set[str]` and `step = 0`:
    - If `current_hash in visited`: raises `CorruptManifestError` (cycle).
    - Adds `current_hash` to `visited`.
    - Calls `load_verified_commit(dataset_name, current_hash)`:
      - On `ObjectNotFoundError`: if `step == 0 and not started_from_head`,
        raises `CommitNotFoundError`; otherwise (missing `head.head` or broken
        `parent_hash` link) raises `CorruptManifestError`.
    - Yields commit, increments `step`, advances `current_hash =
      commit.parent_hash`; stops when `current_hash is None` or `step == limit`.

### Pure Commit Diffing (`diff_commits`)

`diff_commits(older: CommitManifest, newer: CommitManifest) -> CommitDiff`
performs zero I/O and compares:

- **Files** (sorted logical paths):
  - `added_files`: paths in `newer.files` only.
  - `removed_files`: paths in `older.files` only.
  - `modified_files`: paths in both where
    `dumps_jcs(file_entry_to_payload(older.files[p])) !=
    dumps_jcs(file_entry_to_payload(newer.files[p]))` (type-strict against
    Python `1 == True` / `0 == False`).
  - `unchanged_files`: remaining shared paths, sorted.
- **Tags**: order-preserving added (`t in newer and t not in older`) and
  removed (`t in older and t not in newer`).
- **Metadata** (sorted top-level keys): `metadata_added`, `metadata_removed`,
  and `metadata_changed` where `dumps_jcs(older.metadata[k]) !=
  dumps_jcs(newer.metadata[k])`.

## `GarbageCollector` Design (`kirin.engine.gc`)

```python
class GarbageCollector:
    def __init__(
        self,
        backend: StorageBackend,
        commit_engine: CommitEngine | None = None,
        *,
        max_manifest_bytes: int = COMMIT_MAX_BYTES,
    ) -> None:
        """If commit_engine is None, constructs
        CommitEngine(backend, max_manifest_bytes=max_manifest_bytes) (without a
        CommitCache). When commit_engine is provided, uses
        commit_engine.max_manifest_bytes uniformly for all manifest reads.
        """
        ...

    def collect(
        self,
        *,
        older_than: timedelta = timedelta(hours=24),
        dry_run: bool = True,
        delete_orphan_commits: bool = True,
    ) -> GCReport: ...
```

### Operational Precondition (Quiescence) & Scale Note

Per HLD Decision 6, `GarbageCollector.collect()` requires **catalog write
quiescence** (no concurrent commits running against the catalog during the
sweep). A `last_modified` grace window alone cannot protect against concurrent
deduplicating writers reusing an old unreferenced blob. As defense in depth,
Step 6 revalidates every scanned dataset's `head.json` `ObjectVersion` and
dataset prefix list immediately before deletion and aborts with
`ConcurrentCommitError` if any mutation occurred during marking.

**Scale bound (v1)**: Marking retains live blob hashes and scanned blob
`ObjectInfo` entries in memory (comfortable up to ~1M blobs). Catalogs with
tens of millions of blobs can later swap to a two-pass streaming or
SQLite-spilled sweep without changing the on-disk format or public API.

### Fail-Closed 6-Step Mark-and-Sweep Algorithm

**Global fail-closed rule**: **Any** exception raised during Steps 2–6
(pre-delete) — including mid-iteration `StorageError` from
`list_prefix`/`list_with_delimiter`, `CorruptManifestError`,
`UnsupportedFormatError`, `IntegrityError`, `CommitNotFoundError`, or any
unexpected error, except the explicitly scoped past-cutoff corrupt-orphan
handling in Step 4 — immediately aborts `collect()` before deleting a single
object.

1. **Validate inputs**: require `isinstance(older_than, timedelta)`
   (`TypeError`), `older_than >= timedelta(0)` (`ValueError`; emit
   `logger.warning` if `older_than == timedelta(0)` since grace-window
   protection is disabled), `type(dry_run) is bool` (`TypeError`), and
   `type(delete_orphan_commits) is bool` (`TypeError`).
2. **List ALL blobs FIRST (before scanning datasets)**:
   - Stream `backend.list_prefix(blobs_prefix())`.
   - For each `ObjectInfo`, match `info.path` against
     `re.fullmatch(r"blobs/([0-9a-f]{2})/([0-9a-f]{62})", info.path)`:
     - Valid blob path -> record `all_blobs[part1 + part2] = info`.
     - Unrecognized path under `blobs/` -> log
       `logger.warning("Ignoring unrecognized blob key: {!r}", info.path)` and
       never delete it.
3. **Establish backend-derived `reference_time` and `cutoff_time`**:
   - Attempt ephemeral probe under `.kirin-probe/<uuid4_hex>`:
     - Write `backend.put_if_absent(probe_key(token), b"kirin-gc-clock")`,
       read `probe_info = backend.head(probe_key(token))`, always delete in
       `finally`.
     - Set `reference_time = probe_info.last_modified`, `clock_source =
       "backend_probe"`.
   - If `dry_run=True` and the probe fails with `StorageAuthError` or
     `StorageNotSupportedError` (read-only dry-run caller), fall back to
     `reference_time = utc_now()`, `clock_source = "local_clock_fallback"`
     (documented approximation). On `dry_run=False`, probe failure aborts
     `collect()`.
   - Compute `cutoff_time = reference_time - older_than`. Never clamp
     `reference_time` upward to observed object `last_modified` values (one
     future-dated object would collapse the grace window). If any listed object
     has `info.last_modified > reference_time + timedelta(minutes=5)`, log a
     clock-skew `logger.warning` (using `{!r}`) and keep `cutoff_time`
     anchored to `reference_time` (future-dated objects remain protected because
     `info.last_modified > cutoff_time`).
4. **Mark reachable commits, grace manifests, and preserved orphans**:
   - Snapshot candidate dataset prefixes via
     `datasets_listing = backend.list_with_delimiter(datasets_prefix())`.
   - Record `observed_heads: dict[str, ObjectVersion | None] = {}` for
     pre-delete revalidation in Step 6.
   - For each prefix `datasets/<name>`:
     - Validate `name`; skip invalid names with
       `logger.warning("Skipping invalid dataset dir: {!r}", prefix)` (never
       delete unrecognized paths).
     - Read `head_state = commit_engine.read_head(name)` (aborts on any error).
     - Record `observed_heads[name] = head_state[1] if head_state else None`.
     - If `head_state is not None` and `head_state[0].head is not None`: walk
       full `commit_engine.iter_history(name)` (with cycle detection), adding
       every commit hash to `live_commits[name]` and every `entry.hash` in
       `commit.files.values()` to `live_blobs`.
     - Scan all objects under `commits_prefix(name)` via
       `backend.list_prefix()` (even when `head.json` is absent, catching a
       first commit interrupted before Step 3):
       - Match `info.path` against exact
         `datasets/<name>/commits/<64-hex>.json`; ignore unrecognized keys with
         `logger.warning("Ignoring unrecognized commit key: {!r}", info.path)`.
       - If `commit_hash in live_commits[name]`: already live.
       - Else if `info.last_modified > cutoff_time` (strictly backend
         `ObjectInfo.last_modified`, never `commit.timestamp`):
         - Read & verify via `backend.get_bytes(info.path,
           max_bytes=self.commit_engine.max_manifest_bytes)` +
           `parse_commit_manifest(...)` and add all `entry.hash` values to
           `live_blobs`. **Any** error (including `CorruptManifestError`,
           `UnsupportedFormatError`, `IntegrityError`, `StorageError`) aborts
           `collect()` immediately.
       - Else (`info.last_modified <= cutoff_time` and unreachable):
         - Parse via `backend.get_bytes(info.path,
           max_bytes=self.commit_engine.max_manifest_bytes)` +
           `parse_commit_manifest(...)`:
           - On `UnsupportedFormatError`: **abort `collect()` immediately**
             (never delete manifests or blobs belonging to a newer format
             version!).
           - On valid manifest: if `not delete_orphan_commits`, add all its
             `entry.hash` values to `live_blobs` (prevents dangling references
             from preserved orphan commits); if `delete_orphan_commits`, append
             `info` to `orphan_commit_candidates`.
           - On `CorruptManifestError` or `IntegrityError` for an unreachable
             manifest past the grace window: if `delete_orphan_commits`, append
             `info` to `orphan_commit_candidates` (corrupt abandoned commit
             past cutoff can be cleaned up); if `not delete_orphan_commits`,
             log warning and leave intact.
5. **Compute deletion sets**:
   - `orphan_blob_infos`: all `info` in `all_blobs` where `h not in live_blobs`
     and `info.last_modified <= cutoff_time` (reporting sorted hashes `h` as
     `GCReport.orphan_blobs`).
   - `skipped_grace_blobs`: sorted hashes `h` where `h not in live_blobs` and
     `info.last_modified > cutoff_time`.
   - `commits_to_delete`: `orphan_commit_candidates` when
     `delete_orphan_commits=True`, else `[]`.
6. **Pre-delete quiescence recheck & delete (only if `dry_run=False`)**:
   - When `not dry_run` and (`commits_to_delete` or `orphan_blob_infos`):
     - Re-list `datasets_prefix()` and re-read `head.json` for every valid
       dataset prefix: if the set of valid datasets changed or any dataset's
       `ObjectVersion` differs from `observed_heads`, abort immediately with
       `ConcurrentCommitError` without deleting a single object.
     - Delete `commits_to_delete` first via `backend.delete_many([c.path for c
       in commits_to_delete], missing_ok=True)`.
     - Delete `orphan_blob_infos` via `backend.delete_many([b.path for b in
       orphan_blob_infos], missing_ok=True)`.
   - Return immutable `GCReport` (`reclaimable_bytes` = sum of `size` over
     `orphan_blob_infos` and `commits_to_delete`).

## Error Handling

Domain exceptions added to `kirin.exceptions` (extending the storage-layer
table in the [Storage Backend LLD](../storage-backend/LLD.md); every class
inherits from `KirinError`, which overrides `__str__` to return the plain
message string without `KeyError` quote wrapping):

| Condition | Kirin Exception | Parent Class(es) |
| --- | --- | --- |
| `head.json` CAS mismatch (`PreconditionFailedError`), initial `head.json` race (`ObjectAlreadyExistsError`), `expected_parent` mismatch, `skip_if_no_changes` CAS conflict, or GC pre-delete mutation detection | `ConcurrentCommitError` | `KirinError` |
| Commit hash or short prefix matches zero commits | `CommitNotFoundError` | `KirinError`, `KeyError` |
| Short commit prefix (4–63 hex chars) matches `>= 2` reachable commits | `AmbiguousCommitError` | `KirinError`, `ValueError` |
| Dataset `head.json` does not exist on read/update/delete/history | `DatasetNotFoundError` | `KirinError`, `KeyError` |
| `create_dataset(..., exist_ok=False)` when dataset already exists | `DatasetAlreadyExistsError` | `KirinError`, `FileExistsError` |
| `commit()` called with neither `add_files` nor `remove_files` | `EmptyCommitError` | `KirinError`, `ValueError` |
| `remove_files` references a logical path absent from parent commit | `CommitFileNotFoundError` | `KirinError`, `FileNotFoundError` |
| `commit()` or `update_description()` attempted while `Dataset.is_detached` is `True` (defined in `kirin.exceptions`; `CommitEngine` itself is detached-agnostic and `Dataset` raises this error in the Python API LLD) | `DetachedHeadError` | `KirinError` |

Key exception attributes:

- `ConcurrentCommitError`: `dataset_name: str`, `expected_parent: str | None`.
- `CommitNotFoundError`: `dataset_name: str`, `commit_ref: str`.
- `AmbiguousCommitError`: `prefix: str`, `matches: tuple[str, ...]`.
- `CommitFileNotFoundError`: `dataset_name: str`, `logical_path: str`.
- `DetachedHeadError`: `dataset_name: str`, `current_commit: str`.

## Edge Cases

- **Concurrent identical blob uploads**: Two writers upload the same content
  concurrently. One wins `put_if_absent()`; the second catches
  `ObjectAlreadyExistsError`, verifies `head().size == expected_size`, and
  treats it as deduplicated success.
- **Source file mutated or truncated between Pass 1 and Pass 2**: Verifying
  generator raises `IntegrityError` before `StopIteration`; `put_if_absent()`
  aborts without creating the blob, leaving the repository clean.
- **FIFO, directory, or socket passed to `put_blob(Path)`**: Non-blocking
  `os.open(..., O_NONBLOCK)` + `fstat` rejects non-regular files immediately
  with `InvalidPathError` without hanging.
- **Non-seekable stream upload**: Spooled to a private `0o600` temp file while
  hashing in Pass 1 (bounded by optional `max_spool_bytes`), uploaded with
  Pass-2 verification from the open temp fd, and closed/unlinked in `finally`.
- **Empty dataset (`head=None, commit_count=0`)**: Created via
  `create_dataset()`, appears in `list_datasets()`, yields empty
  `iter_history()`, and accepts its first commit via `put_if_match()` (since
  `head.json` already exists with `head=None`).
- **Case-only rename in one commit**: Removing `raw/data.csv` and adding
  `raw/Data.csv` in the same `commit()` call succeeds cleanly (removals apply
  before the collision precheck); adding `raw/Data.csv` without removing
  `raw/data.csv` raises `InvalidPathError`.
- **Removing all files in a dataset**: Allowed (`next_files = {}`); creates a
  valid commit with `files: {}` while keeping history intact.
- **Broken parent link or cycle in history**: `iter_history()` raises
  `CorruptManifestError`; `GarbageCollector.collect()` aborts without deleting
  any objects (fail closed).
- **Short commit prefix collision with an orphan manifest**: Because
  `resolve_commit_ref()` walks only reachable commits from `head.json`,
  uncommitted orphan files under `commits/` never cause false matches or
  ambiguity.
- **Ephemeral `.kirin-probe/<uuid>` on hard crash (`SIGKILL`)**: Probe objects
  are 14–18 bytes, excluded from listings, and always deleted in `finally`; a
  hard crash between create and delete strands one tiny probe object harmlessly
  (accepted residual tradeoff; bucket lifecycle rules can expire `.kirin-probe/`
  after 1 day).
- **Read-only dry-run GC**: Falls back cleanly from backend clock probe to
  `local_clock_fallback` (`utc_now()`) when `dry_run=True` and probe creation
  raises `StorageAuthError` / `StorageNotSupportedError`.

## Dependencies

- **`kirin.storage`**: `StorageBackend`, `ObjectInfo`, `ObjectVersion`,
  `GetResponse`, `layout.*`, `manifests.*`, `canonical_json.*`,
  `kirin.exceptions.*`.
- **`loguru`**: Structured logging of commit/GC summaries and escaped (`{!r}`)
  warnings (never logs credentials or raw file contents).
- **Python standard library**: `contextlib`, `dataclasses`, `datetime`,
  `fcntl` (POSIX non-blocking clear), `hashlib`, `mimetypes`, `os`, `pathlib`,
  `re`, `stat`, `tempfile`, `types`, `typing`, `uuid`.

## Related Documents

- [High-Level Design](../../high-level-design.md)
- [Storage Backend & On-Disk Format LLD](../storage-backend/LLD.md)
- [Blob Store EARS](./blob-store-EARS.md)
- [Commit Protocol EARS](./commit-protocol-EARS.md)
- [Garbage Collection EARS](./garbage-collection-EARS.md)
