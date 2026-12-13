# Credential Providers - EARS

**Parent LLD**: ./LLD.md

## Expiry Parsing & Single-Flight Caching (`kirin.auth.types`)

- [x] **AUTH-CRED-001**: When `parse_credential_expiry(raw)` receives `None`,
  the system shall return `None`.
- [x] **AUTH-CRED-002**: When `parse_credential_expiry(raw)` receives a future
  ISO-8601 timestamp string ending in `"Z"` or an explicit numeric UTC offset
  (such as `"+00:00"` or `"-05:00"`), the system shall return a timezone-aware
  `datetime` normalized to `timezone.utc`.
- [x] **AUTH-CRED-003**: If `parse_credential_expiry(raw)` receives a
  non-`str`, a naive timestamp without offset, a leap second, an unparseable
  string, or a timestamp `<= utc_now()`, then the system shall raise
  `StorageAuthError`.
- [x] **AUTH-CRED-004**: While a cached credential inside
  `SingleFlightCredentialCache` has `expires_at` more than
  `refresh_margin_seconds` (`60.0` default) in the future (or within
  `cache_ttl_seconds` when `expires_at is None`, or indefinitely when both are
  `None`), the system shall return the cached credential without invoking the
  underlying fetch function again, and shall serialize concurrent misses under
  a `threading.Lock` so only one refresh executes.
- [x] **AUTH-CRED-005**: When `invalidate()` is called on
  `HttpCredentialProvider` or `CommandCredentialProvider`, the system shall
  clear its cached credential so the next invocation fetches fresh credentials.

## HTTP Credential Vending (`HttpCredentialProvider`)

- [x] **AUTH-CRED-010**: When `HttpCredentialProvider` executes a `POST` or
  `GET` request against a valid HTTPS vendor endpoint, the system shall send
  `Authorization: Bearer <token>` when `bearer_token` is set, serialize `body`
  as JSON with `Content-Type: application/json` for `POST`, parse the bounded
  JSON response (`<= 65_536` bytes) via `parse_strict_json()`, and return a
  provider-shaped dict (`"s3"`, `"gcs"`, or `"azure"`) matching `obstore`'s
  credential schema.
- [x] **AUTH-CRED-011**: When `HttpCredentialProvider` with `provider="s3"`
  receives either snake_case (`access_key_id`, `secret_access_key`, optional
  `token`/`session_token`, optional `expires_at`) or AWS STS PascalCase
  (`AccessKeyId`, `SecretAccessKey`, optional `SessionToken`, optional
  `Expiration`), the system shall normalize it to
  `{"access_key_id", "secret_access_key", "token", "expires_at"}`.
- [x] **AUTH-CRED-012**: If `HttpCredentialProvider` receives HTTP `401`,
  `403`, any `3xx` redirect, or a JSON payload missing required provider fields
  (or containing multiple Azure credential kinds), then the system shall raise
  `StorageAuthError`.
- [x] **AUTH-CRED-013**: If `HttpCredentialProvider` receives a response body
  exceeding `CREDENTIAL_RESPONSE_MAX_BYTES` (`65_536`), then the system shall
  raise `PayloadTooLargeError`.
- [x] **AUTH-CRED-014**: If `HttpCredentialProvider` is constructed with
  `method="GET"` and `body is not None`, or with an unsupported `method`, then
  the system shall raise `StorageConfigError` (for `GET`+`body`) or
  `ValueError` (for invalid `method`).

## External Command Helper (`CommandCredentialProvider`)

- [x] **AUTH-CRED-020**: When `CommandCredentialProvider` is constructed with a
  valid `Sequence[str]` `command`, the system shall resolve `command[0]` to an
  absolute executable path at construction (excluding CWD on Windows; raising
  `StorageConfigError` if missing), execute via `subprocess.Popen` with
  `shell=False`, `stdin=subprocess.DEVNULL`, `stdout=subprocess.PIPE`, and
  `stderr=subprocess.DEVNULL`, and pass only `dict(env or {})` when
  `inherit_env=False` (or `os.environ` merged with `env` when
  `inherit_env=True`).
- [x] **AUTH-CRED-021**: When `CommandCredentialProvider` with `provider="s3"`
  parses valid AWS `credential_process` Version 1 JSON (`"Version": 1`) or
  snake_case JSON within `65_536` bytes, the system shall return the normalized
  S3 credential dict.
- [x] **AUTH-CRED-024**: If `CommandCredentialProvider` with `provider="s3"`
  receives a JSON payload whose `"Version"` field is present and not exact
  `int` `1`, then the system shall raise `StorageAuthError`.
- [x] **AUTH-CRED-022**: If a command invoked by `CommandCredentialProvider`
  exits with non-zero status or exceeds `timeout_seconds`, then the system
  shall kill and reap the child process and raise `StorageAuthError` containing
  only the exit code or timeout notice with zero stdout or stderr bytes.
- [x] **AUTH-CRED-023**: If a command invoked by `CommandCredentialProvider`
  writes more than `COMMAND_OUTPUT_MAX_BYTES` (`65_536`) to stdout, then the
  system shall kill and reap the child process immediately and raise
  `PayloadTooLargeError`.

## S3-Compatible Presets (`kirin.auth.presets`)

- [x] **AUTH-CRED-030**: When `s3_compatible_options`, `r2_options`,
  `minio_options`, or `b2_options` is called with valid parameters, the system
  shall validate `conditional_put` in `("etag", "none")` (`ValueError`, logging
  a warning when `"none"`) and return a `dict[str, Any]` containing `endpoint`,
  `region`, `virtual_hosted_style_request`, `conditional_put` (default
  `"etag"`), `client_options={"allow_http": True}` when `allow_http=True`, and
  optionally static keys (`access_key_id`, `secret_access_key`, optional
  `session_token`) or `credential_provider` when supplied.
- [x] **AUTH-CRED-031**: When `r2_options(account_id, jurisdiction=...)` is
  called, the system shall validate `account_id` against
  `[A-Za-z0-9_-]{1,64}` (`StorageConfigError`), map `"default"` / `"eu"` /
  `"fedramp"` to `https://{account_id}[.eu|.fedramp].r2.cloudflarestorage.com`,
  and set `region="auto"`.
- [x] **AUTH-CRED-032**: When `b2_options(region, ...)` is called, the system
  shall validate `region` against `[a-z0-9-]+` (`StorageConfigError`) and map
  to `https://s3.{region}.backblazeb2.com`.
- [x] **AUTH-CRED-033**: If any preset receives both static credentials and
  `credential_provider`, or receives only one of `access_key_id` or
  `secret_access_key`, then the system shall raise `StorageConfigError`.

## Optional Cloud SDK Bridges (`kirin.auth.cloud`)

- [x] **AUTH-CRED-040**: If `aws_boto3_provider`, `google_auth_provider`, or
  `azure_identity_provider` is called when its optional SDK (`boto3`,
  `google-auth`/`requests`, `azure-identity`) is not installed, then the system
  shall raise `ImportError` naming the required `pip install kirin[...]` extra.
- [x] **AUTH-CRED-041**: When `aws_boto3_provider` is called with `boto3`
  available, the system shall reject passing both `session` and `profile`
  (`StorageConfigError`), validate `duration_seconds` in `[900, 43200]`
  (`ValueError`), and return a zero-argument `CredentialCallable` whose
  invocation resolves session credentials or calls STS `assume_role` when
  `role_arn` is set, returns a normalized S3 credential dict, and wraps SDK or
  missing-credential failures into scrubbed `StorageAuthError` (`from None`).
- [x] **AUTH-CRED-042**: When `google_auth_provider` is called with
  `google-auth` available, the system shall return a zero-argument
  `CredentialCallable` whose invocation serializes `creds.refresh(Request())`
  under `SingleFlightCredentialCache`, localizes naive `creds.expiry` to
  `timezone.utc`, returns `{"token": str, "expires_at": datetime | None}`, and
  wraps SDK failures into scrubbed `StorageAuthError` (`from None`).
- [x] **AUTH-CRED-043**: When `azure_identity_provider` is called with
  `azure-identity` available, the system shall return a zero-argument
  `CredentialCallable` whose invocation calls `cred.get_token(*scopes)`,
  returns `{"token": str, "expires_at": datetime}` with UTC `expires_at`
  converted from `expires_on`, and wraps SDK failures into scrubbed
  `StorageAuthError` (`from None`).

## Related Documents

- [Authentication & Remote Proxy LLD](./LLD.md)
- [High-Level Design](../../high-level-design.md)
