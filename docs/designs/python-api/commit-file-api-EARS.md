# Commit & File API - EARS

**Parent LLD**: ./LLD.md

## `File` Immutability, Equality & Reads

- [ ] **API-FILE-001**: The system shall expose `File` as an immutable facade
  with read-only properties `path`, `name` (`PurePosixPath(path).name`),
  `hash`, `short_hash` (`hash[:8]`), `size`, `content_type`, and deeply frozen
  `metadata`, with `__eq__` comparing `(path, hash, size, content_type,
  dumps_jcs(metadata))`, `__hash__` returning `hash((path, hash, size,
  content_type))`, and `__repr__` formatting
  `File(path=<path!r>, hash=<short_hash!r>, size=<size>)`.
- [ ] **API-FILE-002**: If `File.read_bytes(max_bytes=...)` receives invalid
  `max_bytes` (not `None` and not `type(v) is int and v >= 1`), then the system
  shall raise `ValueError`.
- [ ] **API-FILE-030**: If `File.read_bytes(max_bytes=...)` is called with
  `max_bytes is not None` and `self.size > max_bytes`, then the system shall
  raise `PayloadTooLargeError` before reading.
- [ ] **API-FILE-003**: When `File.read_bytes(max_bytes=None)` runs while
  `cache` is configured and (`cache.config.max_bytes is None` or `self.size <=
  cache.config.max_bytes`), the system shall read via `open_verified_blob`
  (propagating `IntegrityError`, `StorageError`, and `CachePermissionError`);
  otherwise it shall read via `blob_store.read_verified_bytes(self.hash,
  self.size, max_bytes=max_bytes)`.
- [ ] **API-FILE-004**: When `File.read_text(encoding="utf-8", max_bytes=None)`
  is called, the system shall return `self.read_bytes(max_bytes=max_bytes)`
  decoded with `encoding`.
- [ ] **API-FILE-005**: When `File.iter_chunks(chunk_size=DEFAULT_CHUNK_SIZE)`
  is called, the system shall stream directly via
  `blob_store.iter_verified_chunks(self.hash, self.size,
  chunk_size=chunk_size)`, bypassing `LocalCache`.
- [ ] **API-FILE-006**: If `File.open` receives a `mode` other than `"rb"` or
  `"r"`, then the system shall raise `ValueError`.
- [ ] **API-FILE-007**: When `File.open(mode="rb", verify=True)` is called, the
  system shall ignore `buffer_size` and `encoding` and open a verified seekable
  binary handle via `open_verified_blob`.
- [ ] **API-FILE-008**: When `File.open(mode="rb", verify=False,
  buffer_size=...)` is called, the system shall emit an `{!r}`-escaped `loguru`
  warning and open an unverified remote reader via
  `blob_store.open_unverified_reader(self.hash, self.size,
  buffer_size=buffer_size)`, bypassing `LocalCache`.
- [ ] **API-FILE-009**: When `File.open(mode="r", encoding=..., verify=...)` is
  called, the system shall wrap the binary handle in
  `io.TextIOWrapper(raw_fh, encoding=encoding)` inside a context manager that
  closes the `TextIOWrapper` (and underlying handle) on `__exit__`.

## `File.download_to` Containment & Caching

- [ ] **API-FILE-010**: When `File.download_to(dest_path, overwrite=False)`
  runs pre-flight checks in LLD step order, the system shall reject a symlink
  or Windows junction at `dest_path` (`InvalidPathError`), raise
  `FileExistsError` when `overwrite=False` and `os.path.lexists(dest_path)`,
  reject `".."` inside any non-existent tail segment of `dest_path`
  (`InvalidPathError`), resolve the deepest existing ancestor once as
  `ancestor_resolved`, and reject any newly created symlink or junction parent
  directory (`InvalidPathError`).
- [ ] **API-FILE-011**: Where `LocalCache` is configured on `File`,
  `File.download_to` shall attempt up to 2 tries on non-`StorageError`
  `FileNotFoundError` (`cache.get_or_fetch_blob` + `copy_or_reflink(...,
  mode="auto", overwrite=overwrite)`), re-raising `(IntegrityError,
  StorageError, CachePermissionError, InvalidPathError, FileExistsError)`
  first, and fall back to `blob_store.download_verified` on a second
  `FileNotFoundError`, `CacheEntryTooLargeError`, or cache-local `OSError`.
- [ ] **API-FILE-012**: When `File.download_to` runs with `cache=None`, the
  system shall download via `blob_store.download_verified(self.hash, self.size,
  dest, overwrite=overwrite)`.
- [ ] **API-FILE-013**: When `File.download_to` completes file placement on
  either the cached or uncached branch, the system shall verify post-publish
  that `dest` is neither a symlink nor a junction and `dest.resolve() ==
  expected_canonical_dest` (anchored on `ancestor_resolved`), unlinking `dest`
  and raising `InvalidPathError` on escape.

## `Commit` Facade & Delegation

- [ ] **API-FILE-020**: The system shall expose `Commit` (constructible via
  `Commit.from_manifest(manifest, blob_store, cache=..., root_uri=...)`) as an
  immutable facade with read-only properties `manifest`, `hash`, `short_hash`
  (`hash[:8]`), `dataset_name`, `parent_hash`, `is_initial`, `message`,
  `timestamp`, `tags`, deeply frozen `metadata`, sorted `MappingProxyType`
  `files`, `file_count`, and `total_size`.
- [ ] **API-FILE-021**: The system shall define `Commit.__eq__` and
  `Commit.__hash__` over `(self.dataset_name, self.hash)`, and `Commit.__repr__`
  shall truncate `message` at 60 characters (`msg[:57] + "..."` when longer)
  and format `message` with `{!r}`.
- [ ] **API-FILE-022**: When `Commit.get_file(path)` or `Commit.has_file(path)`
  is called, the system shall normalize `path` and return `None` or `False` on
  `TypeError`, `InvalidPathError`, or missing key.
- [ ] **API-FILE-023**: When `Commit.read_bytes`, `read_text`, `open_file`, or
  `download_file` is called for a logical `path`, the system shall normalize
  `path` (propagating `TypeError`/`InvalidPathError`), raise
  `CommitFileNotFoundError(self.dataset_name, norm_path)` if absent, and
  otherwise delegate to the matching `File` method.
- [ ] **API-FILE-024**: When `Commit.materialize(dest_dir, ...)`,
  `Commit.local_files(link_mode=...)`, or `Commit.diff(other)` is called, the
  system shall delegate to `materialize_commit`, `LocalFileView`, and
  dataset-agnostic `diff_commits(self.manifest, other.manifest)` respectively.

## Related Documents

- [Python Library API LLD](./LLD.md)
- [High-Level Design](../../high-level-design.md)
