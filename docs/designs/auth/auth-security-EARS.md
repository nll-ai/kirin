# Auth Security - EARS

**Parent LLD**: ./LLD.md

## TLS, Redirect & Header Injection Defenses

- [x] **AUTH-SEC-001**: If `HttpCredentialProvider`, any preset in
  `kirin.auth.presets`, or `HttpProxyBackend` receives an `http://` URL without
  `allow_http=True`, an embedded `userinfo` segment, a query string, a
  fragment, or a non-HTTP(S) scheme, then the system shall raise
  `StorageConfigError`.
- [x] **AUTH-SEC-002**: Where `allow_http=True` is enabled on
  `HttpCredentialProvider`, any S3 preset, or `HttpProxyBackend`, the system
  shall emit a `loguru` warning naming `allow_http=True` and the sanitized URL
  (without credentials).
- [x] **AUTH-SEC-003**: If a caller passes an `ssl_context` with
  `verify_mode != ssl.CERT_REQUIRED` or `check_hostname is False` to
  `HttpCredentialProvider` or `HttpProxyBackend`, then the system shall raise
  `StorageConfigError`.
- [x] **AUTH-SEC-004**: If any header name, header value, or bearer token in
  `HttpCredentialProvider` or `HttpProxyBackend` contains `\r`, `\n`, `\x00`,
  or ASCII control characters, then the system shall raise `ValueError`.
- [x] **AUTH-SEC-005**: While `HttpProxyBackend` has
  `allow_presigned_redirects=False` (default), if the server returns any `3xx`
  status, then the system shall raise `StorageError`.
- [x] **AUTH-SEC-006**: Where `HttpProxyBackend` has
  `allow_presigned_redirects=True`, when following a `307` or `302` on `GET`
  (max 1 hop, rejecting embedded `userinfo` and non-`https://` unless
  `allow_http=True`), the system shall build a fresh request with zero proxy or
  caller headers (stripping `Authorization`, `X-Kirin-Protocol-Version`,
  `Cookie`, and custom `headers`, forwarding only `Range` when applicable) and
  use the validated `ssl_context`.
- [x] **AUTH-SEC-007**: If `allowed_redirect_hosts` passed to
  `HttpProxyBackend` is a bare `str` or `bytes`, then the system shall raise
  `TypeError`.
- [x] **AUTH-SEC-008**: If `allow_presigned_redirects=True` with
  `allowed_redirect_hosts is None`, or if `allowed_redirect_hosts` contains an
  empty or dot-only entry, then the system shall raise `StorageConfigError`.
- [x] **AUTH-SEC-009**: If a presigned redirect target host fails exact or DNS
  label-boundary suffix match against `allowed_redirect_hosts`, then the system
  shall raise `StorageError`.

## Command Execution, Dependency & Secret Hygiene

- [x] **AUTH-SEC-010**: If `CommandCredentialProvider` receives a bare `str` or
  `bytes` for `command`, then the system shall raise `TypeError`.
- [x] **AUTH-SEC-014**: If `CommandCredentialProvider` receives an empty
  `command` or any non-`str`, empty, or NUL-containing element, then the system
  shall raise `ValueError`.
- [x] **AUTH-SEC-011**: The system shall redact tokens, headers, arguments,
  `env`, and secrets from `repr()` on `HttpCredentialProvider`,
  `CommandCredentialProvider`, `HttpProxyBackend`, and all `kirin.auth.cloud`
  providers, and shall never log credentials or command stdout/stderr.
- [x] **AUTH-SEC-012**: The system shall never import `obstore` inside any
  module of `kirin.auth`, keeping `kirin.storage.obstore_backend` the sole
  `obstore`-importing module, and shall keep `[project.dependencies]` in
  `pyproject.toml` strictly limited to `obstore` and `loguru` (placing `boto3`,
  `google-auth`/`requests`, and `azure-identity` solely in
  `[project.optional-dependencies]`).
- [x] **AUTH-SEC-013**: The system shall export all public `kirin.auth` symbols
  in `kirin.auth.__all__` cleanly when none of the optional cloud SDK extras
  are installed.

## Related Documents

- [Authentication & Remote Proxy LLD](./LLD.md)
- [High-Level Design](../../high-level-design.md)
