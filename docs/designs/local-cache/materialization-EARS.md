# Materialization - EARS

**Parent LLD**: ./LLD.md

## Staged Placement (`copy_or_reflink` & `MaterializationSymlinkGuard`)

- [x] **CACHE-MAT-001**: When `MaterializationSymlinkGuard.check_dest_root`
  validates a valid `dest_dir`, the system shall create `dest_dir` if absent
  and return the canonical `dest_root`.
- [x] **CACHE-MAT-030**: If `MaterializationSymlinkGuard.check_dest_root`
  receives a `dest_dir` that is a symlink, a Windows junction, or an existing
  non-directory path, then the system shall raise `InvalidPathError`.
- [x] **CACHE-MAT-002**: When `MaterializationSymlinkGuard.check_target`
  validates a normalized relative path under `dest_root`, the system shall walk
  every component from `dest_root` downward (using `O_NOFOLLOW | O_DIRECTORY`
  `dir_fd` traversal on POSIX where supported), raising `InvalidPathError` if
  any component is a symlink or Windows junction or resolves outside
  `dest_root`.
- [x] **CACHE-MAT-003**: When `MaterializationSymlinkGuard.verify_published`
  checks a published `target`, the system shall verify `target` is neither a
  symlink nor a Windows junction and resolves inside `dest_root`.
- [x] **CACHE-MAT-004**: If `MaterializationSymlinkGuard.verify_published`
  detects a symlink, junction, or path resolving outside `dest_root`, then the
  system shall unlink `target` and raise `InvalidPathError`.
- [x] **CACHE-MAT-005**: When `copy_or_reflink(src, dst, mode=...,
  overwrite=...)` stages a file for any `LinkMode`, the system shall populate a
  fresh sibling `.kirin-mat-<uuid4_hex>` temp file inside `dst.parent`, never
  open or truncate `dst` directly, publish atomically (`os.replace` for
  `overwrite=True`; POSIX `os.link`+`os.unlink` or `renameat2(RENAME_NOREPLACE)`
  fallback or Windows `os.rename` for `overwrite=False`, raising
  `FileExistsError` on race), and unlink the temp file in `finally` on any
  error.
- [x] **CACHE-MAT-006**: When `copy_or_reflink` runs with `mode="auto"` or
  `mode="reflink"`, the system shall attempt CoW reflink (`clonefile` with
  `CLONE_NOFOLLOW` on macOS, `FICLONE` on Linux), unlink any created temp path
  on unsupported errno (`EXDEV`, `ENOTSUP`, `EOPNOTSUPP`, `EINVAL`, `EPERM`,
  `ENOSYS`) or Windows, and fall back to `"copy"` under `mode="auto"` or raise
  `CacheError` under `mode="reflink"`.
- [x] **CACHE-MAT-007**: If `copy_or_reflink` encounters `ENOENT` reading
  `src` (concurrent eviction), then the system shall unlink any temp path and
  propagate `FileNotFoundError`.
- [x] **CACHE-MAT-031**: If `copy_or_reflink` encounters any other `OSError`
  (such as `ENOSPC` or `EACCES`), then the system shall unlink any temp path
  and propagate that `OSError`.
- [x] **CACHE-MAT-008**: When `copy_or_reflink` runs with `mode="hardlink"`,
  the system shall set `src` read-only (`0o400` on POSIX), call
  `os.link(src, tmp_path)` (mapping `EXDEV`, `ENOTSUP`, `EOPNOTSUPP`, `EPERM`,
  and `EMLINK` to `CacheError`), verify via `fstat` that `src` and `tmp_path`
  share `(st_ino, st_dev)` with `(st_mode & 0o222) == 0`, and unlink `tmp_path`
  and fall back to `"copy"` if that `fstat` verification fails.

## Commit Checkout (`materialize_commit`)

- [x] **CACHE-MAT-010**: If `materialize_commit` receives invalid `link_mode`
  (not in `("auto", "copy", "reflink", "hardlink")`), non-`bool` `overwrite`,
  or `cache is not None` with `root_uri is None`, then the system shall raise
  `ValueError`.
- [x] **CACHE-MAT-032**: If `materialize_commit` is called with
  `link_mode == "hardlink"` while `cache is not None` and
  `cache.config.verify_on_hit != "sha256"`, then the system shall raise
  `CacheError`.
- [x] **CACHE-MAT-011**: When `materialize_commit` receives a `paths` subset,
  the system shall normalize and deduplicate every path and raise
  `CommitFileNotFoundError` before creating or writing any file if any
  requested path is absent from `commit.files`.
- [x] **CACHE-MAT-012**: When `materialize_commit` executes pre-flight checks,
  the system shall call `MaterializationSymlinkGuard.check_target(dest_root,
  rel_path)` for every selected path (raising `InvalidPathError` on violation),
  shall raise `FileExistsError` when `overwrite=False` and
  `os.path.lexists(target)` is `True` before writing any file, and shall
  re-check `check_target` after creating parent directories for each file.
- [x] **CACHE-MAT-013**: When `materialize_commit` stages a file with
  `cache is not None`, the system shall call `cache.get_or_fetch_blob` and
  `copy_or_reflink`, increment `cache_hits += int(hit)` and `cache_misses +=
  int(not hit)`, call `MaterializationSymlinkGuard.verify_published`, and
  return a `MaterializeReport` with `dest_dir`, `commit_hash`, sorted
  `MappingProxyType` `files`, `cache_hits`, `cache_misses`, and `total_bytes`
  equal to the sum of materialized file sizes.
- [x] **CACHE-MAT-014**: If the cached staging branch of `materialize_commit`
  raises `IntegrityError`, `StorageError`, `CachePermissionError`,
  `InvalidPathError`, `FileExistsError`, or an explicit
  `link_mode="reflink"`/`"hardlink"` `CacheError`, then the system shall
  re-raise that exception immediately before any retry or fallback.
- [x] **CACHE-MAT-015**: If the cached staging branch of `materialize_commit`
  raises a non-`StorageError` `FileNotFoundError`, then the system shall retry
  once and on a second `FileNotFoundError` (or on `CacheEntryTooLargeError` or
  cache-local `OSError`) log a `loguru` warning, fall back to
  `blob_store.download_verified(entry.hash, entry.size, target,
  overwrite=overwrite)`, increment `cache_misses += 1`, and run
  `verify_published`.
- [x] **CACHE-MAT-016**: When `materialize_commit` runs with `cache=None`, the
  system shall download each selected file via
  `blob_store.download_verified(entry.hash, entry.size, target,
  overwrite=overwrite)`, increment `cache_misses += 1`, run
  `verify_published`, and return `MaterializeReport`.

## Lazy Local View (`LocalFileView`)

- [x] **CACHE-MAT-020**: If `LocalFileView` is constructed with
  `link_mode="hardlink"` or with `cache is not None` and `root_uri is None`,
  then the system shall raise `ValueError`.
- [x] **CACHE-MAT-021**: When `LocalFileView.__enter__` runs, the system shall
  create a private `0o700` staging directory via
  `tempfile.mkdtemp(prefix="kirin-view-")` and return the active
  `LocalFileView` (including for commits with zero files).
- [x] **CACHE-MAT-022**: When `LocalFileView.__exit__` runs, the system shall
  remove only the temporary staging directory via `shutil.rmtree` (logging a
  `loguru` warning on cleanup error rather than masking any body exception) and
  leave persistent `LocalCache` entries intact.
- [x] **CACHE-MAT-023**: If a caller accesses `view[...]` or
  `materialize_all()` before `__enter__` or after `__exit__`, or attempts to
  re-enter an already entered or exited `LocalFileView`, then the system shall
  raise `RuntimeError`.
- [x] **CACHE-MAT-024**: While `LocalFileView` is active, the system shall
  perform zero downloads on `len(view)` (equals `len(commit.files)`),
  `iter(view)` / `view.keys()` (sorted logical paths), `path in view` (`False`
  on non-`str` or invalid path), and `view.materialized_paths()`, and shall
  lazily stage every file in `commit.files` on `view.values()`, `view.items()`
  (matching `keys()` 1-for-1), and `view.materialize_all()`.
- [x] **CACHE-MAT-025**: When `view[logical_path]` is accessed inside an active
  `LocalFileView`, the system shall map non-`str` keys, `InvalidPathError`, or
  absent paths to `KeyError`, serialize concurrent lookups via a per-view
  `threading.Lock`, stage the file once under `<staging_dir>/<normalized_path>`
  via `materialize_commit`, and return the cached `Path` on repeated lookups.
- [x] **CACHE-MAT-026**: Where `LocalFileView` runs on POSIX, the system shall
  register an `os.register_at_fork(after_in_child=...)` hook that
  re-initializes the registry lock without acquiring the parent lock and marks
  all inherited views inactive so child processes never remove the parent's
  staging directory.

## Related Documents

- [Local Cache & File Materialization LLD](./LLD.md)
- [High-Level Design](../../high-level-design.md)
