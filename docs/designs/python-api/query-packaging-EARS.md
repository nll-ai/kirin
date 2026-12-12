# Query & Packaging - EARS

**Parent LLD**: ./LLD.md

## Query Helpers (`kirin.query`)

- [ ] **API-QRY-001**: If a `key_path` passed to `get_metadata_value` or any
  `metadata_*` predicate is not a `str`, then the system shall raise
  `TypeError`.
- [ ] **API-QRY-002**: If a `key_path` passed to `get_metadata_value` or any
  `metadata_*` predicate is empty or contains empty dot-separated segments
  (`""`, `"a..b"`, `".a"`, `"a."`), then the system shall raise `ValueError`.
- [ ] **API-QRY-003**: When `get_metadata_value(metadata, key_path,
  default=None)` traverses dot-separated segments across `Mapping` levels, the
  system shall return `default` whenever any segment is absent or any
  intermediate value is not a `Mapping`.
- [ ] **API-QRY-004**: When `metadata_exists(key_path)` evaluates a metadata
  mapping, the system shall return `True` if the final key is present even when
  its value is `None` (JSON `null`), and return `False` if any segment is
  missing or an intermediate value is not a `Mapping`.
- [ ] **API-QRY-005**: When `metadata_equals(key_path, expected)` is
  constructed, the system shall eagerly pre-split `key_path` and precompute
  `dumps_jcs(expected)`, raising `ValueError` immediately on non-JSON values,
  `NaN`/`Infinity`, or out-of-range integers.
- [ ] **API-QRY-006**: When a `metadata_equals` predicate evaluates a metadata
  mapping, the system shall compare `dumps_jcs(actual)` against the precomputed
  `expected` bytes so `1` never matches `True` and `0` never matches `False`,
  returning `False` if the key is missing.
- [ ] **API-QRY-007**: When `metadata_in(key_path, allowed)` is constructed,
  the system shall reject bare `str` or `bytes` for `allowed` with `TypeError`
  and eagerly materialize `frozenset(dumps_jcs(v) for v in allowed)`, raising
  `ValueError` immediately on invalid JSON values and remaining unaffected by
  one-shot iterators.
- [ ] **API-QRY-008**: When a `metadata_in` predicate evaluates a metadata
  mapping, the system shall test `dumps_jcs(actual)` membership in the
  precomputed `frozenset` and return `False` if the key is missing.
- [ ] **API-QRY-009**: If `metadata_gt`, `metadata_gte`, `metadata_lt`, or
  `metadata_lte` is constructed with a `bool` or non-finite (`NaN`/`Infinity`)
  `threshold`, then the system shall raise `ValueError`.
- [ ] **API-QRY-010**: When a `metadata_gt`, `metadata_gte`, `metadata_lt`, or
  `metadata_lte` predicate evaluates a metadata mapping, the system shall match
  only values satisfying `type(val) in (int, float)` and `math.isfinite(val)`,
  returning `False` for `bool`, missing keys, or non-numeric values.
- [ ] **API-QRY-011**: If `find_commits(commits, tags=None,
  metadata_filter=None, limit=None)` receives invalid `limit` (not `None` and
  not `type(limit) is int and limit >= 0`), then the system shall raise
  `ValueError`.
- [ ] **API-QRY-030**: If `find_commits` receives a bare `str` or `bytes` for
  `tags`, then the system shall raise `TypeError`.
- [ ] **API-QRY-012**: When `find_commits` runs with valid inputs, the system
  shall return `[]` immediately when `limit == 0`, require matching commits to
  contain all specified tags, stop consuming `commits` as soon as `limit`
  matches are collected, and propagate exceptions raised by `metadata_filter`
  or `commits` unchanged.

## Exports, Dependencies & Secret Hygiene

- [ ] **API-QRY-020**: The system shall declare `requires-python = ">=3.13"`
  and restrict core `[project.dependencies]` in `pyproject.toml` strictly to
  `obstore` and `loguru`, excluding web UI, CLI, widget, notebook, and cloud
  SDK packages (`fastapi`, `uvicorn`, `jinja2`, `boto3`, `s3fs`, `gcsfs`,
  `pillow`, `keyring`, `anywidget`, `typer`, `ipynbname`, `json5`,
  `pyprojroot`).
- [ ] **API-QRY-021**: The system shall never import `obstore` inside
  `kirin.storage.backend`, `kirin.engine`, `kirin.cache`, `kirin.api`, or
  `kirin.query`, isolating all `obstore` imports strictly inside
  `kirin.storage.obstore_backend`.
- [ ] **API-QRY-022**: The system shall export `Catalog`, `Dataset`, `Commit`,
  `File`, `FileAddition`, `CommitResult`, `CommitDiff`, `GCReport`,
  `UnsetType`, `UNSET`, `StorageBackend`, `ObjectInfo`, `ObjectVersion`,
  `GetResponse`, `ListDelimiterResult`, `HeadManifest`, `CommitManifest`,
  `FileEntry`, `verify_cas_support`, `CacheConfig`, `CacheStats`,
  `EvictionReport`, `LocalCache`, `LocalFileView`, `MaterializeReport`,
  `LinkMode`, `ViewLinkMode`, `MetadataPredicate`, `query`, and all
  `kirin.exceptions` classes in `kirin.__all__`, and shall export all 10 query
  symbols in `kirin.query.__all__`.
- [ ] **API-QRY-023**: When `kirin` is imported, the system shall not add,
  remove, or mutate any global `loguru` sink.
- [ ] **API-QRY-024**: When `repr()` is called on `Catalog`, `Dataset`,
  `Commit`, or `File`, the system shall omit `storage_options` and any canary
  userinfo or query token (such as `access_key`, `secret_key`, or `sig=`) from
  the returned string.
- [ ] **API-QRY-025**: The system shall scrub embedded `userinfo`, query
  tokens, and credential parameters from every `KirinError` exception message
  surfaced through `Catalog`, `Dataset`, `Commit`, or `File`.

## Related Documents

- [Python Library API LLD](./LLD.md)
- [High-Level Design](../../high-level-design.md)
