# HTTP Proxy Backend - EARS

**Parent LLD**: ./LLD.md

## Protocol Conformance, Headers & Entry Validation

- [x] **AUTH-PRXY-001**: The system shall implement all 12 members of
  `kirin.StorageBackend` on `HttpProxyBackend` so
  `isinstance(proxy, StorageBackend)` is `True` and `verify_cas_support(proxy)`
  succeeds against a Wire Protocol v1 server.
- [x] **AUTH-PRXY-002**: When `HttpProxyBackend` executes any proxy request,
  the system shall open a fresh `http.client` connection per operation (closed
  in `finally`), percent-encode each key segment individually via
  `urllib.parse.quote(seg, safe="")`, encode list query parameters via
  `urllib.parse.urlencode()`, send `X-Kirin-Protocol-Version: 1`, and send
  `Authorization: Bearer <token>` when `token_provider` is configured.
- [x] **AUTH-PRXY-003**: When `HttpProxyBackend` receives an `ETag` response
  header, the system shall strip any leading `W/` and surrounding quotes,
  reject `"`, `\`, control/bidi characters, or length `> 1_024`
  (`StorageError`), and store the bare token in `ObjectVersion.e_tag` (and
  validate `X-Kirin-Version` against control/bidi characters and length
  `<= 1_024`).
- [x] **AUTH-PRXY-004**: When `HttpProxyBackend.put_if_match` runs, the system
  shall validate at entry that at least one of `e_tag` or `version` is
  non-`None`, reject `"`, `\`, control/bidi characters, or length `> 1_024` in
  `expected_version.e_tag` and control/bidi characters or length `> 1_024` in
  `expected_version.version` (`ValueError`), and send `If-Match: "{e_tag}"`
  and/or `X-Kirin-If-Version: {version}`.

## Reads, Streaming, Range Reader & Writes

- [x] **AUTH-PRXY-010**: When `HttpProxyBackend.head` or `exists` runs, the
  system shall issue `HEAD /v1/objects/{key}`, returning `ObjectInfo` or `True`
  on `200`, and raising `ObjectNotFoundError` (`head`) or returning `False`
  (`exists`) on `404`.
- [x] **AUTH-PRXY-011**: When `HttpProxyBackend.get_bytes(key, max_bytes=...)`
  runs, the system shall stream at most `max_bytes + 1` bytes and abort the
  connection with `PayloadTooLargeError` before buffering if `Content-Length`
  or streamed bytes exceed `max_bytes` (including after an allowed presigned
  redirect).
- [x] **AUTH-PRXY-012**: When `HttpProxyBackend.get_stream(key, chunk_size=...)`
  runs, the system shall yield `bytes` chunks directly from the socket response
  without buffering the full payload in memory, yielding zero chunks for a
  0-byte object.
- [x] **AUTH-PRXY-013**: When `HttpProxyBackend.open_reader(key, buffer_size=...,
  size=...)` runs, the system shall return a context-managed `io.BufferedReader`
  wrapping `ProxyStreamReader(io.RawIOBase)` whose `writable()` returns
  `False`, issuing `HEAD` when `size is None`, returning `b""` with zero HTTP
  requests when `total_size == 0`, `pos >= total_size`, or `requested == 0`,
  issuing `Range: bytes={pos}-{end}` for non-empty reads, stream-discarding
  `pos` bytes and reading at most `min(end - pos + 1, total_size - pos)` bytes
  on `200 OK`, and raising `StorageError` on HTTP `416`, on a body that ends
  before `expected_len` bytes are read (either `206` or `200` branch), or on
  a `200` body that ends before `pos` bytes are discarded.
- [x] **AUTH-PRXY-014**: When `HttpProxyBackend.put_if_absent` uploads `bytes`
  or an `Iterable[bytes]`, the system shall send `PUT /v1/objects/{key}` with
  `If-None-Match: *` (`Content-Length` for `bytes`; HTTP/1.1
  `Transfer-Encoding: chunked` for iterables), returning `ObjectVersion` on
  `200`/`201` and raising `ObjectAlreadyExistsError` on `409`/`412`.
- [x] **AUTH-PRXY-015**: If an `Iterable[bytes]` passed to
  `HttpProxyBackend.put_if_absent` raises an exception before exhaustion, then
  the system shall close the TCP socket without sending the terminal
  `0\r\n\r\n` chunk and propagate the original exception.
- [x] **AUTH-PRXY-016**: If `HttpProxyBackend.put_if_match` receives HTTP
  `404`, `409`, or `412`, then the system shall raise
  `PreconditionFailedError`.
- [x] **AUTH-PRXY-017**: If `HttpProxyBackend.put_if_match` receives HTTP
  `501`, then the system shall raise `StorageNotSupportedError`.

## Deletion, Paginated Listing & Error Mapping

- [x] **AUTH-PRXY-020**: When `HttpProxyBackend.delete(key, missing_ok=...)`
  receives HTTP `404`, the system shall succeed as a no-op when
  `missing_ok=True` and raise `ObjectNotFoundError` when `missing_ok=False`.
- [x] **AUTH-PRXY-021**: When `HttpProxyBackend.delete_many(keys,
  missing_ok=...)` runs, the system shall short-circuit with zero HTTP requests
  on empty `keys`, validate all keys upfront, chunk `POST /v1/delete-many`
  batches to `<= 1000` keys, cap `200` JSON responses at `LIST_PAGE_MAX_BYTES`
  (`PayloadTooLargeError`), and raise `ObjectNotFoundError` naming `missing[0]`
  when `missing_ok=False` and `missing` is non-empty.
- [x] **AUTH-PRXY-022**: When `HttpProxyBackend.list_prefix` or
  `list_with_delimiter` paginates proxy JSON responses, the system shall cap
  each page at `LIST_PAGE_MAX_BYTES` (`16 MiB`, raising `PayloadTooLargeError`
  on breach), enforce `LIST_MAX_PAGES` (`10_000`), `LIST_MAX_ITEMS`
  (`1_000_000`), `LIST_MAX_CURSOR_BYTES` (`4_096`), and a `seen_cursors` cycle
  set (raising `StorageError` on breach), translate any
  `CorruptManifestError`/`UnsupportedFormatError`/`ValueError` from
  `parse_strict_json` into `StorageError`, strip trailing `/` on
  `common_prefixes`, deduplicate sorted results across pages, and filter both
  `common_prefixes` and `objects` via `matches_segment_prefix` and
  `is_internal_hidden_path`.
- [x] **AUTH-PRXY-023**: If `HttpProxyBackend` encounters HTTP `401`/`403`
  (`StorageAuthError`), `413` (`PayloadTooLargeError`), `400` with header
  `X-Kirin-Error: invalid_path` (`InvalidPathError`), or any other `400`,
  `5xx`, or network/TLS error (`StorageError`), then the system shall discard
  unbounded error bodies, scrub via `scrub_error_text()`, and raise with
  `from None`.

## Related Documents

- [Authentication & Remote Proxy LLD](./LLD.md)
- [High-Level Design](../../high-level-design.md)
