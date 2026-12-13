# Commit Protocol - EARS

**Parent LLD**: ./LLD.md

## Construction, Dataset Validation & Lifecycle (`CommitEngine`)

- [x] **ENG-CMT-001**: The system shall expose `backend`, `blob_store`, and
  `max_manifest_bytes` as read-only properties on `CommitEngine`, and shall
  validate `dataset_name` via `validate_dataset_name()` before constructing any
  storage key at the entry of every `CommitEngine` public method.
- [x] **ENG-CMT-002**: Where `blob_store=None` is passed to `CommitEngine`, the
  system shall construct `BlobStore(backend)`.
- [x] **ENG-CMT-003**: When `CommitEngine.dataset_exists(dataset_name)` is
  called, the system shall return `backend.exists(head_key(dataset_name))`.
- [x] **ENG-CMT-004**: When `CommitEngine.list_datasets()` is called, the
  system shall list child prefixes under `datasets_prefix()`, skip invalid
  directory names with an `{!r}`-escaped `loguru` warning, filter to names
  where `backend.exists(head_key(name))` is `True`, and return the sorted list.
- [x] **ENG-CMT-005**: When `CommitEngine.read_head(dataset_name)` reads
  `head.json`, the system shall call `backend.get_bytes(head_key(dataset_name),
  max_bytes=HEAD_MAX_BYTES)`, return `None` on `ObjectNotFoundError`, map
  `PayloadTooLargeError` to `CorruptManifestError`, and return
  `(HeadManifest, resp.info.version)` without sourcing the CAS token from
  `backend.head`.
- [x] **ENG-CMT-006**: When `CommitEngine.create_dataset(dataset_name,
  description="", exist_ok=False, seed_readme=True)` is called, the system
  shall validate `description` (`type(v) is str`, strict UTF-8, no
  `{"Cc", "Cf", "Cs"}` except `\n`/`\t`, raising `ValueError`; encoded
  `head.json <= HEAD_MAX_BYTES`, raising `PayloadTooLargeError`), write
  `head.json` with `head=None` and `commit_count=0` via
  `backend.put_if_absent`, and return the created `HeadManifest` (with
  `seed_readme=False`) or the `HeadManifest` of the seeded first commit (with
  `seed_readme=True`).
- [x] **ENG-CMT-051**: Where `seed_readme=True` (the default) and the dataset was
  newly created, the system shall immediately make the dataset's first commit
  contain exactly one file `README.md` (`content_type="text/markdown"`) rendered
  by `render_seed_readme(dataset_name, description)` starting with
  `# <dataset_name>` and including the description and a
  `## Why this dataset exists` section, tagged `init`, with
  `expected_parent=None`; a crash between the `head.json` write and the seed
  commit shall leave a valid empty dataset.
- [x] **ENG-CMT-007**: If `CommitEngine.create_dataset` encounters
  `ObjectAlreadyExistsError` with `exist_ok=False`, then the system shall raise
  `DatasetAlreadyExistsError`.
- [x] **ENG-CMT-008**: If `CommitEngine.create_dataset` encounters
  `ObjectAlreadyExistsError` with `exist_ok=True`, then the system shall
  re-read and return the existing `HeadManifest` unchanged (never seeding a
  README into an existing dataset), raising `ConcurrentCommitError` if deleted
  concurrently.
- [x] **ENG-CMT-009**: When `CommitEngine.update_description(dataset_name,
  description)` is called, the system shall validate `description` with the
  same rules as `create_dataset`, read `(head, version)` via `read_head`
  (raising `DatasetNotFoundError` if `None`), preserve `head.head` and
  `head.commit_count`, update `description` and `updated_at=utc_now()`, swap
  via `backend.put_if_match`, and translate `PreconditionFailedError` to
  `ConcurrentCommitError`.
- [x] **ENG-CMT-050**: When `CommitEngine.delete_dataset(dataset_name,
  missing_ok=False)` is called, the system shall delete `head.json` first
  (mapping `ObjectNotFoundError` to `DatasetNotFoundError` when
  `missing_ok=False`), delete all objects under `commits_prefix(dataset_name)`
  via `delete_many(missing_ok=True)`, and leave shared objects under `blobs/`
  untouched.

## Upfront Commit Input Validation (Zero I/O Before Passing)

- [x] **ENG-CMT-010**: If `CommitEngine.commit` receives a `message` that is
  not a `str`, is blank after `.strip()`, fails strict UTF-8, exceeds
  `MESSAGE_MAX_BYTES`, or contains `{"Cc", "Cf", "Cs"}` other than `\n`/`\t`,
  then the system shall raise `ValueError` before performing any storage I/O.
- [x] **ENG-CMT-011**: If `CommitEngine.commit` receives empty `add_files` and
  empty `remove_files`, then the system shall raise `EmptyCommitError` before
  performing any storage I/O.
- [x] **ENG-CMT-012**: When `CommitEngine.commit` normalizes `add_files` and
  `remove_files` via `normalize_logical_path()`, the system shall reject
  case-folded duplicate paths inside `add_files` (`InvalidPathError`), reject
  exact duplicate paths inside `remove_files` (`InvalidPathError`), and reject
  exact-path overlap between `add_files` and `remove_files` (`ValueError`)
  before any storage I/O.
- [x] **ENG-CMT-013**: If any `FileAddition.content_type` (when not `None`)
  fails `type(v) is str`, exceeds `CONTENT_TYPE_MAX_LEN` (`255`) ASCII
  characters, fails `type/subtype` token syntax before optional `;` parameters,
  or contains control/CR/LF/bidi characters, then `CommitEngine.commit` shall
  raise `ValueError` before any storage I/O.
- [x] **ENG-CMT-014**: If any tag in `CommitEngine.commit` is not a non-empty
  strict UTF-8 `str` free of `{"Cc", "Cf", "Cs"}` characters, then the system
  shall raise `ValueError` before any storage I/O, and valid `tags` shall be
  deduplicated preserving first-seen order.
- [x] **ENG-CMT-015**: If commit `metadata` (when not `None`) or any
  `FileAddition.metadata` is not a `Mapping` with `str` keys, or fails
  `dumps_jcs(metadata, max_depth=31)` for commit metadata or `dumps_jcs(meta,
  max_depth=29)` for per-file metadata (including non-finite numbers, ints
  outside `[-(2**53 - 1), 2**53 - 1]`, or non-JSON types), then
  `CommitEngine.commit` shall raise `ValueError` before any storage I/O.
- [x] **ENG-CMT-016**: If `expected_parent` passed to `CommitEngine.commit` is
  neither `UNSET` nor `None`, then the system shall validate `expected_parent`
  via `validate_sha256` before any storage I/O.

## 3-Step Crash-Safe Commit Protocol & `skip_if_no_changes`

- [x] **ENG-CMT-020**: If `CommitEngine.commit` receives an explicit
  `expected_parent` (`is not UNSET`) that does not equal the live
  `head.json`'s `head` hash (or `None` when absent or empty), then the system
  shall raise `ConcurrentCommitError` before uploading blobs or writing a
  manifest.
- [x] **ENG-CMT-021**: When `CommitEngine.commit` applies `remove_files` to the
  parent commit's files, the system shall raise `CommitFileNotFoundError` for
  any path absent from the parent and shall permit atomic case-only renames
  (removing `raw/data.csv` and adding `raw/Data.csv` in one commit) by applying
  removals prior to the sequential collision precheck.
- [x] **ENG-CMT-022**: If the sequential pre-upload collision check detects a
  case-folded duplicate against a differently-cased existing key or a
  case-folded segment-prefix collision (existing-vs-added or added-vs-added),
  then `CommitEngine.commit` shall raise `InvalidPathError` before uploading
  any blob.
- [x] **ENG-CMT-023**: When `CommitEngine.commit` executes Step 1 for each
  `FileAddition` whose `content_type` is `None`, the system shall infer
  `content_type` via `mimetypes.guess_type(norm_path, strict=False)[0]`
  (validated against the `content_type` rule when non-`None`) and tally
  `uploaded_blobs` and `deduplicated_blobs` from `BlobStore.put_blob`.
- [x] **ENG-CMT-024**: If `skip_if_no_changes=True` and `parent_hash is not
  None` and canonical `dumps_jcs` bytes of `next_files` equal canonical
  `dumps_jcs` bytes of `parent.files`, then `CommitEngine.commit` shall
  revalidate `head.json` atomically via `backend.put_if_match(head_key(name),
  raw_head_bytes, head_version)` and return `CommitResult(manifest=parent,
  head=head, skipped=True, uploaded_blobs=..., deduplicated_blobs=...)` without
  writing a commit manifest.
- [x] **ENG-CMT-025**: If the `skip_if_no_changes` `put_if_match` revalidation
  raises `PreconditionFailedError`, then `CommitEngine.commit` shall raise
  `ConcurrentCommitError`.
- [x] **ENG-CMT-026**: When `CommitEngine.commit` executes Step 2, the system
  shall compute `commit_hash` via RFC 8785 JCS SHA-256 (including
  `dataset_name`, excluding `hash`), serialize via
  `serialize_commit_manifest(manifest, max_bytes=self.max_manifest_bytes)`,
  write `commits/<commit_hash>.json` via `backend.put_if_absent`, and on
  `ObjectAlreadyExistsError` re-read via `backend.get_bytes(...,
  max_bytes=self.max_manifest_bytes)` and verify via `parse_commit_manifest`
  (raising `IntegrityError` on tamper).
- [x] **ENG-CMT-027**: When `CommitEngine.commit` executes Step 3, the system
  shall build `new_head` preserving `prior_desc`, incrementing `commit_count =
  prior_count + 1`, and setting `updated_at = now_utc`, write via
  `backend.put_if_match` when `head.json` existed or `backend.put_if_absent`
  when absent, and return `CommitResult(manifest=manifest, head=new_head,
  skipped=False, uploaded_blobs=..., deduplicated_blobs=...)`.
- [x] **ENG-CMT-028**: If Step 3 raises `PreconditionFailedError` (on existing
  `head.json`) or `ObjectAlreadyExistsError` (on initial `head.json`), then
  `CommitEngine.commit` shall raise `ConcurrentCommitError` leaving prior
  `head.json` intact.
- [x] **ENG-CMT-029**: If `CommitEngine.commit` fails during Step 1 or after
  Step 2 before Step 3, then the system shall leave `head.json` pointing to its
  previous valid commit without modifying `head.json`.
- [x] **ENG-CMT-030**: If `commit_cache.put_commit` or
  `commit_cache.get_commit` raises an error during commit or read, then
  `CommitEngine` shall log a `loguru` warning and continue without failing the
  commit or read operation.

## Lookup, History Traversal, Diffing & Exceptions

- [x] **ENG-CMT-040**: When `CommitEngine.resolve_commit_ref` is called, the
  system shall reject refs not matching `re.fullmatch(r"[0-9a-f]{4,64}", ref)`
  with `ValueError`, return 64-char hashes directly in O(1), and resolve
  4–63-char prefixes by walking reachable history from `head.json` (raising
  `CommitNotFoundError` on zero matches and `AmbiguousCommitError` on two or
  more matches so orphan manifests never shadow live history).
- [x] **ENG-CMT-041**: When `CommitEngine.get_commit` loads a commit, the
  system shall consult optional `CommitCache` first, fetch via
  `backend.get_bytes(commit_key(name, full_hash),
  max_bytes=self.max_manifest_bytes)` on miss (mapping `ObjectNotFoundError` to
  `CommitNotFoundError` and `PayloadTooLargeError` to `CorruptManifestError`),
  verify via `parse_commit_manifest`, and call `commit_cache.put_commit`.
- [x] **ENG-CMT-042**: When `CommitEngine.iter_history(dataset_name,
  start_ref=None, limit=None)` is called, the system shall validate `limit`
  (`None` or `type(limit) is int and limit >= 0`, else `ValueError`) and
  resolve `head.json` or `start_ref` eagerly at call time (raising
  `DatasetNotFoundError` when `start_ref is None` and `head.json` is absent,
  and yielding zero items when `limit == 0` on a valid dataset).
- [x] **ENG-CMT-043**: When `CommitEngine.iter_history` traverses commits, the
  system shall raise `CommitNotFoundError` if an explicit `start_ref` is absent
  at `step == 0`, raise `CorruptManifestError` if `head.head` or any subsequent
  `parent_hash` manifest is missing, and raise `CorruptManifestError` if any
  `parent_hash` cycle is detected via a `visited` set.
- [x] **ENG-CMT-044**: When `diff_commits(older, newer)` compares two
  `CommitManifest` instances without I/O, the system shall return a frozen
  `CommitDiff` with sorted `MappingProxyType` file and metadata diffs comparing
  file entries and metadata values via canonical `dumps_jcs` bytes so `1` and
  `True` (and `0` and `False`) always register as modified.
- [x] **ENG-CMT-045**: When any `KirinError` subclass (including `KeyError`
  subclasses `CommitNotFoundError` and `DatasetNotFoundError`) is formatted via
  `str(exc)`, the system shall return the plain error message without extra
  single-quote wrapping. (`CommitEngine` itself is detached-agnostic;
  `DetachedHeadError` is raised by `Dataset` and pinned in
  `../python-api/catalog-dataset-api-EARS.md`.)

## Related Documents

- [Commit Engine & Concurrency LLD](./LLD.md)
- [High-Level Design](../../high-level-design.md)
