# Catalog & Dataset API - EARS

**Parent LLD**: ./LLD.md

## Configuration & Input Normalization

- [x] **API-CAT-001**: When `resolve_cache(None, root_uri)` is called, the
  system shall return `LocalCache(CacheConfig())` if
  `default_cache_enabled(root_uri)` is `True` and `None` otherwise.
- [x] **API-CAT-002**: When `resolve_cache(True, root_uri)` is called, the
  system shall return `LocalCache(CacheConfig())` regardless of
  `default_cache_enabled(root_uri)`.
- [x] **API-CAT-040**: When `resolve_cache(False, root_uri)` is called, the
  system shall return `None`.
- [x] **API-CAT-041**: When `resolve_cache(config, root_uri)` receives a
  `CacheConfig` instance, the system shall return `LocalCache(config)`.
- [x] **API-CAT-042**: When `resolve_cache(cache, root_uri)` receives an
  existing `LocalCache` instance, the system shall return that instance
  unchanged.
- [x] **API-CAT-003**: If `resolve_cache` receives any type other than `None`,
  `bool` (`type(cache) is bool`), `CacheConfig`, or `LocalCache` (including
  non-`bool` integers), then the system shall raise `TypeError`.
- [x] **API-CAT-004**: If `normalize_add_files` receives a bare `str` or
  `bytes`, a non-`str` mapping key, an `io.TextIOBase` text-mode stream, or an
  unsupported object (such as a scikit-learn model or matplotlib/plotly figure),
  then the system shall raise `TypeError`.
- [x] **API-CAT-044**: When `normalize_add_files` receives `None` or an empty
  mapping or sequence, the system shall return `()`.
- [x] **API-CAT-005**: When `normalize_add_files` receives a non-empty
  `Mapping[str, FileSource]`, the system shall convert `str` values to
  `Path(value)` (always a local filesystem path, never raw text) and preserve
  `Path`, `bytes`, and readable binary streams (`isinstance(v, io.IOBase)` with
  callable `read`, or duck-typed readable streams not subclassing
  `io.TextIOBase`; a custom stream yielding `str` fails later in
  `BlobStore.put_blob` with `TypeError`) as `FileAddition` entries.
- [x] **API-CAT-006**: When `normalize_add_files` receives a `Sequence[Path |
  str | FileAddition]`, the system shall pass `FileAddition` items through
  (applying the same non-`TextIOBase` source check) and map `Path` or `str`
  items to logical path `Path(item).name`, raising `InvalidPathError` on empty
  `.name`.

## `Catalog` Operations

- [x] **API-CAT-010**: The system shall accept cloud configuration on
  `Catalog.__init__` and `Dataset.__init__` solely through `root` +
  `storage_options` (exposing zero provider-specific auth keyword arguments
  such as `aws_profile`, `gcs_token`, `gcs_project`, or `azure_account_key`),
  shall forward `chunk_size` and `max_manifest_bytes` to `BlobStore` and
  `CommitEngine`, and shall never retain `storage_options` on `Catalog` or
  `Dataset`.
- [x] **API-CAT-011**: When `Catalog` is constructed, the system shall delegate
  backend creation to `resolve_backend`, expose sanitized `root_uri`, trusted
  `backend`, and `cache` as read-only properties, and format `Catalog.__repr__`
  as `Catalog(root_uri=<sanitized_root_uri>)`.
- [x] **API-CAT-012**: When `Catalog.datasets()`, `len(catalog)`,
  `has_dataset(name)`, or `name in catalog` is called, the system shall return
  sorted existing dataset names, their count, validated membership
  (`InvalidPathError`/`TypeError` on invalid name in `has_dataset`), and
  exception-free `False` for non-`str` or invalid names in `__contains__`.
- [x] **API-CAT-013**: When `Catalog.create_dataset(name, description="",
  exist_ok=False, seed_readme=True)` succeeds, the system shall create
  `head.json` (and the seeded `README.md` first commit when `seed_readme=True`)
  via `CommitEngine.create_dataset` and return an attached `Dataset` constructed
  via `Dataset.from_components` sharing the catalog's engine and cache with
  `_head_loaded = True` and `_observed_head` set to the resulting `HeadManifest`
  (so `current_commit` is the seed commit and `read_text("README.md")` works).
- [x] **API-CAT-014**: If `Catalog.create_dataset` runs with `exist_ok=False`
  on an existing dataset, then the system shall raise
  `DatasetAlreadyExistsError`.
- [x] **API-CAT-043**: If `Catalog.create_dataset` hits a concurrent-delete
  race under `exist_ok=True`, then the system shall raise
  `ConcurrentCommitError`.
- [x] **API-CAT-015**: When `Catalog.get_dataset(name,
  create_if_missing=False)` runs, the system shall read `head.json` without
  writing, raise `DatasetNotFoundError` if absent, and otherwise return an
  attached `Dataset` sharing the catalog's engine and cache with
  `_head_loaded = True` and `_observed_head` set to the observed `HeadManifest`.
- [x] **API-CAT-016**: When `Catalog.get_dataset(name,
  create_if_missing=True)` runs, the system shall delegate to
  `Catalog.create_dataset(name, exist_ok=True)`.
- [x] **API-CAT-017**: When `Catalog.delete_dataset(name, missing_ok=False)` or
  `Catalog.verify_cas()` is called, the system shall delegate to
  `CommitEngine.delete_dataset` and `verify_cas_support(self.backend)`.
- [x] **API-CAT-018**: When `Catalog.gc(...)` is called, the system shall
  delegate to `GarbageCollector.collect` (defaulting to
  `older_than=timedelta(hours=24)`, `dry_run=True`,
  `delete_orphan_commits=True`, raising `ConcurrentCommitError` on Step-6
  pre-delete head mutation), and `Dataset` shall expose no `gc()` method.

## `Dataset` State Machine, Commits & Checkout

- [x] **API-CAT-020**: When standalone `Dataset(root, name, ...)` is
  constructed, the system shall validate `name` via `validate_dataset_name`,
  perform zero repository writes (a missing local root dir may be created per
  `LocalStore(mkdir=True)`), start attached (`is_detached == False`,
  `_head_loaded == False`), expose sanitized `root_uri`, and format
  side-effect-free `Dataset.__repr__` as
  `Dataset(name=<name!r>, root_uri=<root_uri!r>, detached=<is_detached>)` with
  zero I/O.
- [x] **API-CAT-021**: When `Dataset.from_components(name, engine, cache=...,
  initial_head=...)` is called, the system shall validate `name` via
  `validate_dataset_name`, share `engine` and `cache`, and set `_head_loaded =
  True` and `_observed_head = initial_head` when `initial_head is not UNSET`.
- [x] **API-CAT-022**: When `Dataset.exists()` or `Dataset.description` is
  accessed, `exists()` shall delegate to `engine.dataset_exists(self.name)` and
  `description` shall lazily call `refresh()` once if `not _head_loaded` and
  return `_observed_head.description` when present or `""` when absent.
- [x] **API-CAT-023**: While `Dataset.is_detached` is `False` and
  `_head_loaded` is `False`, reading `Dataset.current_commit` shall call
  `refresh()` once before resolving the active commit.
- [x] **API-CAT-024**: While `Dataset.is_detached` is `False` and
  `_observed_head` is non-`None` with `_observed_head.head` non-`None`, reading
  `Dataset.current_commit` shall lazily load `_active_commit` via
  `engine.get_commit` whenever `_active_commit` is `None` or has a mismatched
  hash, translating a missing live `head.head` manifest to
  `CorruptManifestError`.
- [x] **API-CAT-025**: When `Dataset.refresh()` runs, the system shall read
  fresh `head.json`, set `_head_loaded = True`, set `_observed_head = None`
  (and `_active_commit = None` when attached) if absent, update `_observed_head`
  and attached `_active_commit` if present (translating a missing live
  `head.head` manifest to `CorruptManifestError`), and keep the pinned commit
  unchanged when detached.
- [x] **API-CAT-026**: When `Dataset.latest_commit()` runs, the system shall
  read fresh `head.json` without mutating `_is_detached`, `_head_loaded`,
  `_observed_head`, or `_active_commit`, returning the latest `Commit` or
  `None` if absent or empty (translating a missing live `head.head` manifest to
  `CorruptManifestError`).
- [x] **API-CAT-027**: While `Dataset.is_detached` is `True`, calling
  `Dataset.commit()` or `Dataset.update_description()` shall immediately raise
  `DetachedHeadError` before any validation or storage I/O.
- [x] **API-CAT-028**: While `Dataset.is_detached` is `False`, calling
  `Dataset.update_description(description)` shall delegate to
  `CommitEngine.update_description` (propagating `DatasetNotFoundError`,
  `ConcurrentCommitError`, and `PayloadTooLargeError`), set `_head_loaded =
  True` and `_observed_head = new_head`, and clear `_active_commit` if its hash
  differs from `new_head.head`.
- [x] **API-CAT-029**: While `Dataset.is_detached` is `False`, calling
  `Dataset.commit(...)` shall pass the caller's explicit `expected_parent`
  verbatim when `expected_parent is not UNSET`, pass `_observed_head.head` when
  `expected_parent is UNSET` and `_head_loaded` is `True` with
  `_observed_head is not None`, and otherwise pass `UNSET` (implicitly creating
  `head.json` via `put_if_absent` on a brand-new standalone dataset).
- [x] **API-CAT-030**: When `Dataset.commit(...)` succeeds (whether
  `skipped=False` or `skipped=True`), the system shall set `_head_loaded =
  True`, `_observed_head = result.head`, and `_active_commit =
  Commit.from_manifest(result.manifest, ...)` and return `result`.
- [x] **API-CAT-031**: If `Dataset.commit(...)` encounters a concurrent remote
  head advance or concurrent initial-dataset creation, an empty change set, a
  missing `remove_files` path, duplicate basenames or invalid logical paths, or
  an oversized manifest, then the system shall propagate
  `ConcurrentCommitError`, `EmptyCommitError`, `CommitFileNotFoundError`,
  `InvalidPathError`, or `PayloadTooLargeError` respectively.
- [x] **API-CAT-032**: When `Dataset.checkout(None)` is called, the system
  shall read `head.json` (`DatasetNotFoundError` if absent) and load the latest
  `Commit` (`CorruptManifestError` if live `head.head` manifest is missing)
  before mutating instance state, and only on success set `_is_detached =
  False`, `_head_loaded = True`, `_observed_head`, and `_active_commit`.
- [x] **API-CAT-033**: When `Dataset.checkout(commit_ref)` is called with a
  non-`None` ref, the system shall resolve and load the verified `Commit`
  (`ValueError`, `CommitNotFoundError`, or `AmbiguousCommitError` on failure),
  enter detached mode (`is_detached == True`) pinned to that commit even if it
  matches latest `HEAD`, and return the `Commit`.
- [x] **API-CAT-034**: When `Dataset.get_commit(commit_ref)` or
  `Dataset.compare_commits(older_ref, newer_ref)` is called, the system shall
  resolve full 64-char or unique 4–63-char prefixes (raising `ValueError`,
  `CommitNotFoundError`, or `AmbiguousCommitError` on failure) and return a
  verified `Commit` or `CommitDiff`.
- [x] **API-CAT-035**: When `Dataset.iter_history(start_ref=None, limit=None)`
  or `Dataset.history(...)` is called, the system shall validate `limit` and
  resolve `head.json` or `start_ref` eagerly at call time (raising
  `DatasetNotFoundError` on absent dataset even when `limit=0`, and raising
  `ValueError`, `CommitNotFoundError`, or `AmbiguousCommitError` on invalid
  `start_ref`), and shall anchor at `self.current_commit.hash` when
  `is_detached` is `True` and `start_ref is None`.
- [x] **API-CAT-036**: When `Dataset.find_commits(...)` is called, the system
  shall pass the `Dataset.iter_history()` iterator directly into
  `kirin.query.find_commits` without materializing the full history beforehand.
- [x] **API-CAT-037**: While `Dataset.current_commit` is non-`None`, `files`,
  `list_files()`, `has_file()`, `get_file()`, `read_bytes()`, `read_text()`,
  `open_file()`, `download_file()`, `materialize()`, and `local_files()` shall
  delegate directly to `Dataset.current_commit`.
- [x] **API-CAT-038**: While `Dataset.current_commit` is `None`, `files` shall
  return empty `MappingProxyType`, `list_files()` shall return `[]`,
  `has_file()` shall return `False`, `get_file()` shall return `None`, file
  read/open/download helpers shall normalize the path and raise
  `CommitFileNotFoundError`, and `materialize()` and `local_files()` shall
  raise `CommitNotFoundError(self.name, "HEAD")`.

## Related Documents

- [Python Library API LLD](./LLD.md)
- [High-Level Design](../../high-level-design.md)
