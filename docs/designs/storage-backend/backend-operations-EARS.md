# Backend Operations - EARS

**Parent LLD**: ./LLD.md

## Protocol & Module Boundaries

- [x] **STOR-OPS-001**: The system shall expose `StorageBackend` as a
  `@runtime_checkable` `typing.Protocol` in `kirin.storage.backend`.
- [x] **STOR-OPS-002**: The system shall import `obstore` exclusively inside
  `kirin.storage.obstore_backend` and in no other module of `kirin`.
- [x] **STOR-OPS-003**: The system shall omit any unconditional overwrite
  method from `StorageBackend`, permitting writes solely through
  `put_if_absent` and `put_if_match`.
- [x] **STOR-OPS-004**: The system shall validate every `key` via
  `validate_storage_key` and every `prefix` via `validate_storage_prefix`
  before any `StorageBackend` method accesses the underlying store.
- [x] **STOR-OPS-005**: If `ObjectVersion` is constructed with an empty string
  `""` for `e_tag` or `version`, then the system shall raise `ValueError`.
- [x] **STOR-OPS-006**: When `from_obstore_meta` or `from_obstore_put_result`
  converts `obstore` dictionaries, the system shall return frozen `ObjectInfo`
  or `ObjectVersion` dataclasses, normalize empty-string `e_tag` or `version`
  values to `None`, and normalize naive `last_modified` timestamps to UTC.

## URI Resolution & Credential Safety

- [x] **STOR-OPS-010**: When `resolve_backend` receives an existing
  `StorageBackend` with empty `storage_options`, the system shall return that
  backend instance unchanged.
- [x] **STOR-OPS-011**: If `resolve_backend` receives non-empty
  `storage_options` alongside an existing `StorageBackend`, an existing
  `obstore` store, a local path, a `file://` URI, or a `memory://` URI, then
  the system shall raise `StorageConfigError`.
- [x] **STOR-OPS-012**: When `resolve_backend` receives a `Path` or a `str`
  without a `^[A-Za-z][A-Za-z0-9+.-]*://` scheme prefix, the system shall
  expand `~`, canonicalize via `.resolve()`, and construct a `LocalStore` with
  `mkdir=True` and `automatic_cleanup=False`.
- [x] **STOR-OPS-013**: When `resolve_backend` receives a `file://` URI with an
  empty or `localhost` host and no query, fragment, NUL byte, or control
  characters, the system shall decode and canonicalize the path and construct a
  `LocalStore` with `mkdir=True` and `automatic_cleanup=False`.
- [x] **STOR-OPS-014**: If `resolve_backend` receives a `file://` URI with a
  non-empty host other than `localhost`, a query string, a fragment, a NUL
  byte, or control characters, then the system shall raise `InvalidPathError`.
- [x] **STOR-OPS-015**: When `resolve_backend` receives `memory://` or
  `memory:///...`, the system shall construct an isolated `MemoryStore` whose
  `root_uri` is `memory://id-<uuid4_hex>`.
- [x] **STOR-OPS-016**: When `resolve_backend` wraps an injected `obstore`
  store, the system shall derive canonical sanitized `root_uri` values using
  `sanitize_uri(resolved.as_uri())` for `LocalStore`, a weak-key-cached
  `memory://id-<uuid4_hex>` for `MemoryStore`, `sanitize_uri(store.url)` for
  `HTTPStore`, and sanitized `<scheme>://<bucket>[/<prefix>]` for cloud stores.
- [x] **STOR-OPS-017**: When `resolve_backend` receives a `s3://`, `s3a://`,
  `gs://`, `az://`, `azure://`, `abfs://`, or `abfss://` URI, the system shall
  construct the store via `obstore.store.from_url` with default
  `client_options` timeouts `connect_timeout="10s"` and `timeout="60s"` for any
  timeout key omitted by the caller.
- [x] **STOR-OPS-018**: If `resolve_backend` receives a cloud URI containing
  embedded `userinfo`, a query string, or a fragment, then the system shall
  raise `StorageConfigError`.
- [x] **STOR-OPS-019**: If `resolve_backend` receives an `http://`, `https://`,
  or unrecognized URI scheme, then the system shall raise `StorageConfigError`.
- [x] **STOR-OPS-020**: If `obstore.store.from_url` raises
  `UnknownConfigurationKeyError`, then the system shall raise
  `StorageConfigError`.
- [x] **STOR-OPS-021**: Where `allow_invalid_certificates=True` or
  `allow_http=True` is present in `storage_options` or nested `client_options`,
  the system shall emit a `loguru` warning naming only the flag and sanitized
  `root_uri`.
- [x] **STOR-OPS-022**: The system shall discard `storage_options` after
  constructing `ObstoreBackend`, shall never log `storage_options` values or
  raw credentials in any `loguru` record, and shall format
  `ObstoreBackend.__repr__` as `ObstoreBackend(root_uri=<sanitized_root_uri>)`.
- [x] **STOR-OPS-023**: When `ObstoreBackend` or `resolve_backend` translates
  an `obstore` or OS exception into `StorageError`, the system shall scrub URL
  `userinfo`, query strings, `Authorization:` headers, `Bearer` tokens, and
  signature or key parameters via `scrub_error_text` and raise with `from None`.

- [x] **STOR-OPS-024**: When `sanitize_uri(uri)` sanitizes a URI string, the
  system shall strip `userinfo`, `query`, and `fragment`, and strip trailing
  `/` characters while preserving `file:///` and `memory://`.

## Reads, Streaming & Local Symlink Containment

- [x] **STOR-OPS-030**: If `ObstoreBackend.head`, `get_bytes`, `get_stream`, or
  `open_reader` targets a missing key, then the system shall raise
  `ObjectNotFoundError`.
- [x] **STOR-OPS-031**: When `ObstoreBackend.exists` is called, the system
  shall return `True` if the key exists and `False` if the key is absent.
- [x] **STOR-OPS-032**: If `ObstoreBackend.get_bytes` is called with
  `max_bytes < 1` or non-integer `max_bytes` (when not `None`), then the system
  shall raise `ValueError`.
- [x] **STOR-OPS-033**: If `ObstoreBackend.get_bytes` is called with
  `max_bytes` and either `info.size` or streamed bytes exceed `max_bytes`, then
  the system shall raise `PayloadTooLargeError`.
- [x] **STOR-OPS-034**: If `ObstoreBackend.get_stream` is called with
  `chunk_size` outside `[1, MAX_CHUNK_SIZE]`, then the system shall raise
  `ValueError`.
- [x] **STOR-OPS-035**: When `ObstoreBackend.get_stream` is called with a valid
  key and `chunk_size`, the system shall yield plain Python `bytes` chunks
  inside a context manager without buffering the entire object in memory
  (treating `chunk_size` as a minimum chunk hint where yielded chunks may
  exceed `chunk_size`).
- [x] **STOR-OPS-036**: If `ObstoreBackend.open_reader` is called with
  `buffer_size` outside `[1, MAX_CHUNK_SIZE]` or negative `size`, then the
  system shall raise `ValueError`.
- [x] **STOR-OPS-037**: When `ObstoreBackend.open_reader` is called with valid
  parameters, the system shall return a context-managed `io.BufferedReader`
  wrapping `ObstoreStreamReader(io.RawIOBase)` whose `writable()` returns
  `False`, whose reads return plain `bytes`, and whose open and read errors are
  translated through `ObstoreBackend`.
- [x] **STOR-OPS-038**: When `ObstoreBackend.open_reader` is called with an
  explicit `size` larger than the stored object, the system shall raise
  `StorageError` at read time.
- [x] **STOR-OPS-039**: When `ObstoreBackend.open_reader` is called with an
  explicit `size` smaller than the stored object, the system shall truncate
  reads at `size` bytes.
- [x] **STOR-OPS-040**: The system shall not perform whole-blob SHA-256
  verification inside `ObstoreBackend.open_reader`.
- [x] **STOR-OPS-041**: Where `ObstoreBackend` wraps a `LocalStore`, the system
  shall verify `resolved_root` is a real directory, walk path components from
  `resolved_root` downward before every operation, and raise `InvalidPathError`
  if any component is a symlink or resolves outside `resolved_root`.
- [x] **STOR-OPS-042**: Where `ObstoreBackend` wraps a `LocalStore`, if any
  entry returned by `list_prefix` or `list_with_delimiter` traverses a symlink
  outside `resolved_root`, then the system shall raise `InvalidPathError`.

## Listing, Deletion & Error Translation

- [x] **STOR-OPS-050**: When `list_prefix` or `list_with_delimiter` is called
  with a non-empty prefix, the system shall match whole path-segment boundaries
  only so `"datasets/sales"` matches `"datasets/sales/..."` and never
  `"datasets/sales_2025/..."`.
- [x] **STOR-OPS-051**: The system shall exclude from every `list_prefix` and
  `list_with_delimiter` result any entry whose first path segment after
  `rstrip(". ").casefold()` is in `{".kirin-locks", ".kirin-probe"}`.
- [x] **STOR-OPS-052**: If a backend failure occurs mid-iteration during
  `list_prefix` or during `list_with_delimiter`, then the system shall raise
  `StorageError` rather than returning a truncated listing.
- [x] **STOR-OPS-053**: When `delete` is called on a missing key with
  `missing_ok=True`, the system shall succeed without raising an exception.
- [x] **STOR-OPS-054**: If `delete` is called on a missing key with
  `missing_ok=False`, then the system shall raise `ObjectNotFoundError`.
- [x] **STOR-OPS-055**: When `delete_many` is called with keys, the system
  shall validate all keys upfront before deleting any object and chunk bulk
  `obstore.delete` requests to at most `1000` keys per batch.
- [x] **STOR-OPS-056**: If a bulk `delete_many` batch raises `FileNotFoundError`
  while `missing_ok=True`, then the system shall fall back to per-key deletes
  ignoring only `FileNotFoundError` and propagating auth or I/O errors
  immediately.
- [x] **STOR-OPS-057**: If `obstore` raises `UnauthenticatedError`,
  `PermissionDeniedError`, or local `PermissionError`, then the system shall
  raise `StorageAuthError`.
- [x] **STOR-OPS-058**: If `obstore` raises `NotSupportedError` or a
  non-`LocalStore` raises `NotImplementedError`, then the system shall raise
  `StorageNotSupportedError`.
- [x] **STOR-OPS-059**: If `delete_many` is called with `missing_ok=False` and any
  key is absent, then the system shall raise `ObjectNotFoundError` naming the
  first missing key before deleting any object (verified via `head()` because
  bulk delete is silent about missing keys on S3 and `MemoryStore`).

## Related Documents

- [Storage Backend & On-Disk Format LLD](./LLD.md)
- [High-Level Design](../../high-level-design.md)
