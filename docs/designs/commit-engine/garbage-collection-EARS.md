# Garbage Collection - EARS

**Parent LLD**: ./LLD.md

## Initialization & Input Validation

- [ ] **ENG-GC-001**: Where `commit_engine=None` is passed to
  `GarbageCollector`, the system shall construct
  `CommitEngine(backend, max_manifest_bytes=max_manifest_bytes)` internally.
- [ ] **ENG-GC-002**: Where a `commit_engine` instance is supplied to
  `GarbageCollector`, the system shall use `commit_engine.max_manifest_bytes`
  uniformly for all manifest reads during `collect()`.
- [ ] **ENG-GC-003**: Where `older_than`, `dry_run`, or `delete_orphan_commits`
  is omitted from `GarbageCollector.collect()`, the system shall default to
  `older_than=timedelta(hours=24)`, `dry_run=True`, and
  `delete_orphan_commits=True`.
- [ ] **ENG-GC-004**: If `GarbageCollector.collect` receives non-`timedelta`
  `older_than`, non-`bool` `dry_run`, or non-`bool` `delete_orphan_commits`,
  then the system shall raise `TypeError` before performing any I/O.
- [ ] **ENG-GC-005**: If `GarbageCollector.collect` receives `older_than <
  timedelta(0)`, then the system shall raise `ValueError` before performing any
  I/O.
- [ ] **ENG-GC-006**: Where `older_than == timedelta(0)` is passed to
  `GarbageCollector.collect`, the system shall emit a `loguru` warning stating
  that grace-window protection is disabled.

## Scan Ordering & Backend Clock Derivation

- [ ] **ENG-GC-010**: When `GarbageCollector.collect` executes, the system
  shall stream and record all valid `blobs/<2-hex>/<62-hex>` entries via
  `backend.list_prefix(blobs_prefix())` before calling
  `backend.list_with_delimiter(datasets_prefix())`, ignoring unrecognized keys
  under `blobs/` with an `{!r}`-escaped `loguru` warning and never deleting
  them.
- [ ] **ENG-GC-011**: When `GarbageCollector.collect` establishes
  `reference_time`, the system shall write an ephemeral probe object via
  `put_if_absent(probe_key(token), b"kirin-gc-clock")`, read its backend
  `last_modified` via `backend.head`, delete the probe in `finally`, set
  `clock_source="backend_probe"`, and never clamp `reference_time` upward to
  observed object timestamps.
- [ ] **ENG-GC-012**: If the backend clock probe raises `StorageAuthError` or
  `StorageNotSupportedError` with `dry_run=True`, then `GarbageCollector.collect`
  shall fall back to `reference_time = utc_now()` with
  `clock_source="local_clock_fallback"`.
- [ ] **ENG-GC-013**: If the backend clock probe fails with `dry_run=False`,
  then `GarbageCollector.collect` shall abort immediately without deleting any
  object.
- [ ] **ENG-GC-014**: If any listed blob or commit object has
  `info.last_modified > reference_time + timedelta(minutes=5)`, then
  `GarbageCollector.collect` shall emit an `{!r}`-escaped clock-skew `loguru`
  warning and keep `cutoff_time = reference_time - older_than` anchored
  strictly to `reference_time`.

## Fail-Closed Marking & Orphan Handling

- [ ] **ENG-GC-020**: If any exception is raised during Steps 2 through 6
  (pre-delete) of `GarbageCollector.collect` other than the explicitly scoped
  past-cutoff corrupt-orphan handling in `ENG-GC-024`, then the system shall
  abort `collect` immediately without deleting any object.
- [ ] **ENG-GC-021**: When `GarbageCollector.collect` marks datasets, the
  system shall validate every dataset prefix via `validate_dataset_name()`
  (skipping invalid directory names with an `{!r}`-escaped `loguru` warning),
  record `observed_heads[name]` from `read_head(name)`, walk every dataset's
  full reachable `iter_history(name)` adding all reachable commit hashes and
  blob hashes to `live_commits` and `live_blobs`, and ignore unrecognized keys
  under `commits_prefix(name)` with an `{!r}`-escaped `loguru` warning.
- [ ] **ENG-GC-022**: When `GarbageCollector.collect` encounters an unreachable
  commit manifest under `datasets/<name>/commits/<64-hex>.json` whose backend
  `ObjectInfo.last_modified > cutoff_time`, the system shall read and verify
  the manifest via `parse_commit_manifest`, add all its referenced blob hashes
  to `live_blobs`, and abort the sweep without deleting anything if reading or
  verifying raises any error.
- [ ] **ENG-GC-023**: When `GarbageCollector.collect` encounters an unreachable
  commit manifest whose backend `ObjectInfo.last_modified <= cutoff_time`, the
  system shall parse it before deciding deletion, aborting the entire sweep on
  `UnsupportedFormatError`, adding its blob hashes to `live_blobs` when valid
  and `delete_orphan_commits=False`, and appending it to
  `orphan_commit_candidates` when valid and `delete_orphan_commits=True`.
- [ ] **ENG-GC-024**: If an unreachable commit manifest past `cutoff_time`
  raises `CorruptManifestError` or `IntegrityError`, then
  `GarbageCollector.collect` shall append it to `orphan_commit_candidates` when
  `delete_orphan_commits=True`, or log an `{!r}`-escaped `loguru` warning and
  leave it intact when `delete_orphan_commits=False`.
- [ ] **ENG-GC-025**: The system shall evaluate every grace-window comparison
  during `GarbageCollector.collect` strictly against backend
  `ObjectInfo.last_modified` and never against embedded `commit.timestamp` or
  `head.updated_at`.

## Pre-Delete Recheck, Deletion Order & Reporting

- [ ] **ENG-GC-030**: When `GarbageCollector.collect` completes, the system
  shall return a frozen `GCReport` populating `dry_run`, `reference_time`,
  `clock_source`, `cutoff_time`, `scanned_datasets`, `scanned_commits`,
  `scanned_blobs`, `live_blobs`, sorted eligible `orphan_blobs` hashes, sorted
  `skipped_grace_blobs` hashes, sorted eligible `orphan_commits` storage keys
  (empty when `delete_orphan_commits=False`), and `reclaimable_bytes` (summing
  sizes of `orphan_blobs` plus `orphan_commits` only when
  `delete_orphan_commits=True`).
- [ ] **ENG-GC-031**: While `dry_run=True`, `GarbageCollector.collect` shall
  delete zero objects.
- [ ] **ENG-GC-032**: When `GarbageCollector.collect` runs with `dry_run=False`
  and at least one object is scheduled for deletion, the system shall re-list
  `datasets_prefix()` and re-read every valid dataset's `head.json` via
  `read_head` immediately before deleting, aborting with
  `ConcurrentCommitError` (deleting zero objects) if the dataset set or any
  dataset's `ObjectVersion` changed since marking.
- [ ] **ENG-GC-033**: When `GarbageCollector.collect` executes deletions under
  `dry_run=False`, the system shall delete `commits_to_delete` via
  `backend.delete_many(..., missing_ok=True)` before deleting
  `orphan_blob_infos` via `backend.delete_many(..., missing_ok=True)`.

## Related Documents

- [Commit Engine & Concurrency LLD](./LLD.md)
- [High-Level Design](../../high-level-design.md)
