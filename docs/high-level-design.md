# Kirin - High-Level Design

**Created**: 2026-12-11

## Problem Statement

Data scientists and ML engineers need a simple way to version collections of
files (datasets, checkpoints, figures, and pipeline outputs) on local disks and
cloud object stores. Git handles code well, but it struggles with large binary
files and forces users into branching and merge workflows that rarely fit data
artifacts.

The current Kirin implementation (v0.0.15, ~8,500 lines) drifted away from its
original goal of a small, reliable versioning library:

- **Tangled responsibilities**: `Dataset` (~1,030 lines) mixes storage I/O,
  cloud auth flags, scikit-learn serialization, plot rendering, Python
  call-stack inspection, notebook source detection, and HTML widgets.
- **Heavy core dependencies**: Installing the library pulls in FastAPI,
  Uvicorn, Jinja2, Pillow, Keyring, Boto3, `s3fs`, `gcsfs`, `anywidget`, and
  `ipynbname`, even for local file versioning.
- **Unsafe storage and memory model**: Commits rewrite a single mutable
  `commits.json` file (causing silent overwrites on concurrent writes), blobs
  duplicate bytes when renamed, files are read fully into RAM during hashing
  and open operations, and per-dataset orphan cleanup can delete blobs still
  referenced by sibling datasets in the same catalog.
- **Cloud I/O friction**: Relying on `fsspec` brings heavy provider libraries,
  isolated-environment SSL certificate workarounds (`setup_ssl.py`), async
  event-loop conflicts inside notebooks, and inconsistent conditional-write
  semantics across S3, GCS, Azure, and local storage.

This redesign starts over from a **library-first** foundation with a small
pure-Python core, a language-neutral immutable storage format, and a Rust-backed
object-store layer (`obstore`).

## Goals

1. **Minimal, reliable Python library first** - Deliver a small, cleanly
   layered package (`Catalog`, `Dataset`, `Commit`, `File`) with minimal
   dependencies and zero web, UI, or ML-framework coupling.
2. **Crash-safe, concurrent-safe storage** - Store immutable blobs and
   immutable commits on local disks and cloud object stores (S3, GCS, Azure,
   S3-compatible stores) with atomic head updates that reject conflicting
   concurrent writes instead of losing data.
3. **True streaming I/O and predictable caching** - Hash, upload, and read
   large files in chunks without loading whole files into RAM, paired with an
   explicit content-addressed local cache.
4. **Language-neutral on-disk format** - Define a clean, versioned storage
   layout (`format_version: 1`) so other tools or a future Rust core can read
   and write the same repositories without changing a byte on disk.
5. **Clean extension boundaries** - Keep the core API small and stable so
   future layers (CLI, notebook display, artifact helpers, or a web UI) sit
   strictly outside the core as optional packages or extras.

## Non-Goals

- **Branching and merging**: History remains strictly linear per dataset.
- **Central metadata server**: Kirin runs directly against local filesystems
  and object stores with no database or daemon required.
- **Row-level or table-engine versioning**: Kirin versions opaque files, not
  SQL tables or Parquet row deltas (unlike Iceberg or Delta Lake).
- **Web UI, CLI, and notebook widgets (in core)**: Excluded from the core
  library. Any future UI, CLI, or widget package will consume the public
  library API as an optional layer.
- **Automatic ML/plot serialization and stack inspection**: No magic detection
  of scikit-learn models, matplotlib/plotly figures, notebook source files, or
  caller variable names inside `Dataset.commit()`.
- **Legacy repository compatibility**: Clean-slate rewrite starting from a
  fresh Python `pixi` project, with no migration shims for earlier prototypes.

## Target Users

- **Data scientists and ML practitioners**: Version training inputs, trained
  artifacts, and outputs from Python scripts and interactive notebooks
  (Jupyter, Marimo) without managing filenames like `data_v3_final.parquet`.
- **Pipeline and ML engineers**: Read pinned dataset snapshots reproducibly in
  automated jobs and publish new immutable versions safely to shared cloud
  buckets.
- **Tool and library builders**: Embed Kirin as a lightweight dependency inside
  CLIs, experiment trackers, or UIs without inheriting a web server or cloud
  SDK tree.

## Architecture Overview

Kirin is organized into four strict layers. Dependencies point strictly
downward. Optional layers (CLI, widgets, artifact helpers, web UI) live outside
the core and depend only on the public Python API.

```text
┌───────────────────────────────────────────────────────────────────┐
│  Future Optional Layers (out of scope for core)                   │
│  CLI  |  Notebook Display  |  Artifact Helpers  |  Web UI         │
└───────────────────────────────┬───────────────────────────────────┘
                                │ uses public API only
┌───────────────────────────────▼───────────────────────────────────┐
│  1. Public Python API (`kirin`)                                   │
│     Catalog  ->  Dataset  ->  Commit (immutable)  ->  File        │
│     Wraps engine CommitManifest/FileEntry/CommitDiff models       │
└───────────────────────────────┬───────────────────────────────────┘
                                │
┌───────────────────────────────▼───────────────────────────────────┐
│  2. Core Engine (pure Python)                                     │
│  ┌──────────────┐  ┌────────────────────┐  ┌───────────────────┐  │
│  │  BlobStore   │  │  CommitEngine &    │  │    LocalCache     │  │
│  │  - chunked   │  │  GarbageCollector  │  │  - immutable blob │  │
│  │    SHA-256   │  │  - 3-step commit   │  │    & commit cache │  │
│  │  - dedup     │  │  - CAS head swap   │  │  - explicit local │  │
│  │              │  │  - history / GC    │  │    materialization│  │
│  └──────┬───────┘  └─────────┬──────────┘  └─────────┬─────────┘  │
└─────────┼────────────────────┼───────────────────────┼────────────┘
          │                    │                       │
┌─────────▼────────────────────▼───────────────────────▼────────────┐
│  3. StorageBackend Protocol                                       │
│     root_uri / head / exists / get_bytes / get_stream /           │
│     open_reader / put_if_absent / put_if_match / delete /         │
│     delete_many / list_prefix / list_with_delimiter               │
└───────────────────────────────┬───────────────────────────────────┘
                                │
┌───────────────────────────────▼───────────────────────────────────┐
│  4. Default Implementation: ObstoreBackend (`obstore`)            │
│     Rust `object_store` -> Local FS, S3/R2/MinIO, GCS, Azure, Mem │
│     + Optional Auth & Proxy (`kirin.auth`): credential providers, │
│       cloud SDK bridges (`kirin[aws|gcp|azure]`),                 │
│       HttpProxyBackend (HTTPS StorageBackend for locked networks) │
└───────────────────────────────────────────────────────────────────┘
```

### On-Disk Storage Layout (Format v1)

All datasets inside a catalog share one content-addressed blob pool and keep
commit metadata under their own namespace:

```text
<root>/
├── blobs/
│   └── <sha256[:2]>/
│       └── <sha256[2:]>             # Immutable raw bytes (no filename)
├── datasets/
│   └── <dataset_name>/
│       ├── head.json                # Bounded (<=64 KiB) CAS metadata record
│       └── commits/
│           └── <commit_hash>.json   # Immutable full snapshot manifest
├── .kirin-locks/                    # Local filesystem only (never synced)
└── .kirin-probe/                    # Ephemeral probes (never listed/synced)
```

`head.json` stores the latest commit hash (`head`), dataset `description`,
an advisory `commit_count`, and `updated_at`; both commits and description-only
updates modify it through compare-and-swap.

Every commit (unless short-circuited by `skip_if_no_changes=True` after CAS
revalidation) enforces any caller-provided `expected_parent` precondition and
executes in three crash-safe steps:

1. **Upload missing blobs with integrity verification**: Stream each new file
   in chunks to compute its SHA-256 digest (Pass 1), then stream to
   `blobs/<h[:2]>/<h[2:]>` with create-only semantics (Pass 2) while re-hashing
   the stream and aborting with `IntegrityError` if the source mutates mid-read
   (already-present blobs are skipped).
2. **Write immutable commit manifest**: Compute `commit_hash` as SHA-256 over
   the RFC 8785 (JCS) canonical UTF-8 JSON encoding of the commit payload
   (including `dataset_name`, excluding `hash`), and write
   `datasets/<name>/commits/<commit_hash>.json` once with create-only
   semantics.
3. **Swap `head.json` atomically**: Update `datasets/<name>/head.json` using
   compare-and-swap (`If-Match` on the prior version when `head.json` already
   exists, or `If-None-Match` when `head.json` does not yet exist).
   `StorageBackend` raises `PreconditionFailedError` (or
   `ObjectAlreadyExistsError`) on conflict, which `CommitEngine` translates
   into `ConcurrentCommitError`.

All commit reads verify strict RFC 8259 JSON, `format_version == 1`,
`dataset_name`, and the recomputed `commit_hash`. Full blob reads and local
cache fills verify SHA-256 and byte length before exposing or caching bytes.

## Key Design Decisions

### Decision 1: Pure Python Core + `obstore` Storage Backend

**Choice**: Write Kirin's engine and API in pure Python, and use `obstore`
(Python bindings to Apache Arrow's Rust `object_store` crate) as the default
implementation of an internal `StorageBackend` protocol.

**Rationale**: Kirin is I/O-bound, not CPU-bound. Python's standard
`hashlib.file_digest` already hashes files in C at multi-GB/s, and commit
manifests are small JSON documents. Delegating storage I/O to `obstore` gives
native S3, GCS, Azure, S3-compatible, local, and in-memory backends in one
dependency with streaming transfers, reliable cross-cloud conditional puts, no
Python SSL-certificate hacks, and no notebook async event-loop conflicts —
while keeping Kirin itself pure Python with fast iteration and simple releases.

**Alternatives considered**:

- **Full Rust core + PyO3/maturin bindings**: Gains a standalone non-Python CLI
  binary, but adds a Rust toolchain requirement, cross-platform binary wheel
  CI, and FFI friction while the design is still taking shape. Because the
  on-disk format is language-neutral, a Rust core remains a drop-in option
  later.
- **Pure Python + `fsspec`**: Broadest exotic-backend coverage, but drags in
  `s3fs`/`gcsfs`/`boto3`, async notebook issues, and inconsistent conditional
  write APIs across providers. An optional `fsspec` adapter can be added later
  behind `StorageBackend` if users demand non-standard protocols.

### Decision 2: Hash-Only Blobs + Immutable Commits + CAS `head.json`

**Choice**: Store file bytes at `blobs/<h[:2]>/<h[2:]>` without filenames,
store each commit as its own immutable JSON file, and track the latest commit
in a small CAS-protected `head.json`.

**Rationale**:

- Eliminates duplicate storage when identical content appears under different
  filenames or across datasets.
- Keeps commit write cost O(1) instead of rewriting full commit history on
  every commit.
- Prevents silent last-writer-wins data loss on concurrent commits by enforcing
  optimistic concurrency control on `head.json`.
- Makes blobs and commit files safe to cache locally forever with zero cache
  invalidation logic.

**Alternatives considered**:

- **Single mutable `commits.json` (previous prototype)**: Simple on a single
  local machine, but race-prone and O(N) on cloud object stores.
- **Visible filenames in blob paths (`data/<h[:2]>/<h[2:]>/<name>`)**:
  Duplicates bytes on rename and complicates deduplication and garbage
  collection. Logical filenames belong in commit manifests, where users can
  also store nested relative paths (such as `raw/train.parquet`).

### Decision 3: Support Nested Logical Relative Paths in Manifests

**Choice**: Commit manifests map NFC-normalized POSIX relative paths (for
example, `raw/train.parquet`, `eval/metrics.json`) to blob metadata, rejecting
absolute paths, `..` traversal, control/bidi characters, Windows-unsafe
characters or device names, prefix collisions (`a` vs `a/b`), and case-folded
collisions across a commit. Dataset names are lowercase ASCII only.

**Rationale**: The previous prototype stripped directory paths to basenames,
which caused collisions whenever two files shared a basename (for example,
`train/data.csv` and `test/data.csv`). Enforcing cross-platform safe paths and
case-folded NFC uniqueness guarantees commits materialize identically without
silent overwrites on Linux, macOS (case-insensitive APFS), and Windows (NTFS).

**Alternatives considered**:

- **Flat filenames only (previous prototype)**: Forces users to rename files
  to avoid collisions and breaks natural directory layouts.
- **Unrestricted POSIX names**: Allows `Data.csv` and `data.csv` or `CON` to
  silently corrupt or fail when checked out on macOS or Windows.

### Decision 4: Streaming I/O and Verified Content-Addressed Local Cache

**Choice**: Hash and transfer files in chunks across the entire stack. Expose
verified streaming reads (`get_stream()` / `download_to()`), byte/text helpers,
and a predictable local-materialization view backed by an optional verified
content-addressed local disk cache (instead of re-downloading into fresh
temporary directories on every run; short-lived staging views use instant
copy-on-write reflinks or copies from the warm cache so user edits never
corrupt cached files). Every cache write streams to a temporary file, verifies
SHA-256 and byte length, and atomically renames into place; cache hits verify
SHA-256 by default (with an explicit opt-in size-only mode for trusted local
workstations). Direct remote range reads (`open_reader()`) are explicitly
documented as unverified unless served from the verified local cache.

Security requirements for the local cache (detailed in the Local Cache LLD):

- Per-user default cache directory with `0700` directory mode and `0600` file
  mode on POSIX to prevent cross-user leakage on shared machines.
- Per-catalog cache namespacing by default (keyed by sanitized `root_uri`, with
  opt-in shared blob namespace for single-user workstations; separate OS users
  or `cache_dir` paths for cross-credential isolation).
- Symlink-safe containment checks during local materialization so target
  directories cannot be escaped via pre-existing symlinks.

**Rationale**: Large datasets and model weights should never require loading an
entire file into RAM, and unverified caching would allow a single corrupted or
tampered read to poison the cache permanently. A verified content-addressed
local cache makes repeated checkouts and notebook reruns near-instant while
avoiding the broken `dict` behavior of the previous `LazyLocalFiles` wrapper
(whose `.items()` omitted files not yet downloaded).

**Alternatives considered**:

- **Fresh temporary directory per `local_files()` call (previous prototype)**:
  Re-downloads identical blobs on every run and creates fragile cleanup paths.
- **Eagerly download all files on checkout**: Prohibitive when a commit holds
  gigabytes of files and the caller needs only one.

### Decision 5: Library-First Core with Strict Dependency Boundaries

**Choice**: Rebuild from a clean Python `pixi` project and keep the core
`kirin` package strictly focused on storage, versioning, caching, and querying.
Limit core runtime dependencies to `obstore`, `loguru`, and the Python standard
library. Exclude the web UI, CLI, notebook widgets, and automatic ML/plot
serialization from the core package.

**Rationale**: Core users can install Kirin quickly with minimal dependencies,
readable structured logs (`loguru`), and predictable behavior (explicit file
paths or byte streams in, no call-stack frame inspection). Any future CLI,
notebook widget, artifact helper, or web UI will live in separate optional
packages or extras that build strictly on top of the public Python API.

**Alternatives considered**:

- **Monolithic package with all extras built into `Dataset` (previous
  prototype)**: Produces god classes, heavy installs, and brittle cross-cutting
  coupling.

### Decision 6: Catalog-Scoped Garbage Collection with Maintenance Quiescence

**Choice**: Expose orphan cleanup (`gc()`) only at the `Catalog` level (never
on a single `Dataset`), defaulting to `dry_run=True`. `gc()` requires catalog
write quiescence (no concurrent commits during the sweep), lists `blobs/`
before scanning `datasets/`, preserves blobs referenced by any reachable commit
or any commit manifest whose backend `ObjectInfo.last_modified` is within the
grace window, and evaluates the grace window strictly against backend
`ObjectInfo.last_modified` timestamps (never against committer wall-clock
fields like `commit.timestamp` or `head.updated_at`).

**Rationale**: Because `blobs/` is shared across every dataset in a catalog,
dataset-scoped cleanup in the previous prototype could delete blobs still
referenced by sibling datasets. Furthermore, a `last_modified` grace period
alone is **not** safe alongside concurrent writers when deduplication skips
re-uploading an existing old blob: a concurrent commit could reference an old
unreferenced blob just before GC deletes it. Requiring quiescence (plus
`blobs/`-first listing and a backend-derived grace window as defense in depth)
eliminates this data-loss race cleanly in v1.

**Alternatives considered**:

- **Grace period alone with concurrent writers**: Vulnerable to the
  deduplication-vs-GC race where an old unreferenced blob is reused by a
  concurrent commit without updating its `last_modified` timestamp.
- **Per-dataset blob storage**: Eliminates cross-dataset deduplication.
- **Reference counting**: Fragile on object stores without multi-object
  transactions.

### Decision 7: Explicit Cloud Configuration, Pluggable Auth & Proxy Injection

**Choice**: Accept a storage URI (`local path`, `file://`, `memory://`,
`s3://` / `s3a://`, `gs://`, `az://` / `azure://` / `abfs://` / `abfss://`)
plus an optional `storage_options` dictionary, OR an already-built
`StorageBackend` / `obstore` store instance. Rely on standard provider
credential chains by default rather than duplicating provider-specific kwargs
across every class. Support CLI-free and locked-down enterprise setups through
an auth-agnostic `kirin.auth` layer (pure-stdlib HTTP credential vending,
external credential command helpers, S3-compatible presets, optional
`kirin[aws|gcp|azure]` SDK providers, and an HTTPS `HttpProxyBackend`
implementing `StorageBackend`) without adding any required core dependencies.
Catalog URIs and `storage_options` are treated as privileged configuration
(never accepted raw from untrusted end users); `root_uri` and error output
scrub embedded credentials and query tokens, and `http://`/`https://` remain
excluded from default URI string routing.

**Rationale**: Removes provider-specific parameter sprawl (`aws_profile`,
`gcs_token`, `gcs_project`, `azure_account_key`, etc.) from `Catalog` and
`Dataset` constructors, prevents SSRF/MITM exposure from untrusted HTTP URLs,
and prevents accidental credential leaks in logs and exceptions.

**Alternatives considered**:

- **Provider-specific auth kwargs on `Catalog` and `Dataset` (previous
  prototype)**: Couples core domain classes to every cloud provider's auth
  surface and requires code changes whenever providers add new auth modes.
- **Default `http://`/`https://` URI routing**: Exposes future services built
  on Kirin to SSRF and cleartext transport; callers who need read-only HTTP can
  inject `obstore.store.HTTPStore` explicitly.

## Risks and Mitigations

| Risk | Mitigation |
| --- | --- |
| Cold-cache `history(limit=N)` requires walking `parent_hash` links across N small commit GETs on cloud storage, or could loop on corrupted cycles. | Cache verified immutable commit files locally on first fetch; keep commit manifests bounded in size; enforce `visited`-set cycle detection on every history walk. |
| Some S3-compatible object stores silently ignore `If-Match`/`If-None-Match`, and `LocalStore` lacks native `PutMode::Update`. | Encapsulate CAS inside `StorageBackend` (using per-repo `.kirin-locks/` + content digest verification on `LocalStore`), fail loudly when CAS is unsupported, and ship a public `verify_cas_support()` diagnostic helper for testing S3-compatible servers. |
| Orphaned blobs or unreferenced commit files accumulate after crashes or failed CAS retries, while concurrent GC can race with deduplication. | Provide catalog-scoped `gc(older_than=..., dry_run=True)` requiring write quiescence, scanning `blobs/` before `datasets/`, and evaluating the grace window with a backend-derived timestamp. |
| Corrupted or tampered blobs/manifests on storage could silently poison reads or local caches. | Mandate RFC 8785 canonical commit-hash verification on commit reads, SHA-256 + length verification on full blob reads and cache fills, and Pass-2 re-hashing with atomic abort on blob uploads. |
| Users relying on non-`obstore` `fsspec` backends (e.g., SFTP) lose out-of-the-box support. | Keep `StorageBackend` small and documented so an optional `fsspec` adapter can be added without modifying the core engine. |

## Related Designs

- [Storage Backend & On-Disk Format LLD](./designs/storage-backend/LLD.md)
- [Commit Engine & Concurrency LLD](./designs/commit-engine/LLD.md)
- [Local Cache & File Materialization LLD](./designs/local-cache/LLD.md)
- [Python Library API LLD](./designs/python-api/LLD.md)
- [Authentication & Remote Proxy LLD](./designs/auth/LLD.md)
