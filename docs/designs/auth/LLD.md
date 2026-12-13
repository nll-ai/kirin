# Authentication & Remote Proxy - Low-Level Design

**Created**: 2026-12-12
**HLD Link**: ../../high-level-design.md

## Overview

This document specifies Kirin's pluggable authentication and remote-proxy
subpackage (`kirin.auth`), enabling CLI-free, enterprise, S3-compatible, and
network-isolated authentication without adding any required core runtime
dependencies (`obstore` and `loguru` remain the only core dependencies) and
without importing `obstore` outside `kirin.storage.obstore_backend`:

1. **`HttpCredentialProvider`** (`kirin.auth.http_vendor`): pure-stdlib HTTPS
   credential vending client (Okta / WorkOS / Vault / internal STS broker)
   returning thread-safe, cached S3, GCS, or Azure credential dicts for
   `storage_options`.
2. **`CommandCredentialProvider`** (`kirin.auth.command`): pure-stdlib
   `shell=False` external credential helper with bounded pipe reads
   (compatible with AWS `credential_process`, 1Password CLI, Vault CLI, or
   corporate SSO wrappers).
3. **S3-Compatible Presets** (`kirin.auth.presets`): ergonomic `storage_options`
   builders for Cloudflare R2, MinIO, Backblaze B2, and custom S3 endpoints
   (verified against `obstore 0.12.1` `S3Store` / `from_url`).
4. **Optional Cloud SDK Bridges** (`kirin.auth.cloud` + optional extras
   `kirin[aws]`, `kirin[gcp]`, `kirin[azure]`, `kirin[all-auth]`): lazy-import
   `boto3`, `google-auth`, and `azure-identity` providers returning plain
   `obstore`-compatible credential dicts.
5. **`HttpProxyBackend`** (`kirin.auth.http_proxy`): pure-stdlib HTTPS client
   implementing all 12 members of `kirin.StorageBackend` over the **Kirin HTTP
   Storage Proxy Wire Protocol v1** for environments that block direct cloud
   bucket traffic or forbid cloud credentials on client laptops.

## Context

Per the [High-Level Design](../../high-level-design.md),
[Storage Backend LLD](../storage-backend/LLD.md), and
[Python Library API LLD](../python-api/LLD.md):

- Core runtime `[project.dependencies]` remain strictly `obstore` and `loguru`
  (HLD Decision 5). Cloud SDK bridges are optional extras
  (`[project.optional-dependencies]`) imported lazily inside their factories.
- `kirin.storage.obstore_backend` remains the **only** module importing
  `obstore` (`STOR-OPS-002`, `API-QRY-021`). Because `obstore`'s
  `credential_provider` parameter accepts any plain Python callable returning a
  credential `dict`, no module in `kirin.auth` imports `obstore`.
- `Catalog(root, storage_options=...)` and `Dataset(root, name,
  storage_options=...)` stay free of provider-specific auth kwargs; callers
  pass `storage_options={"credential_provider": provider, ...}` or inject an
  `HttpProxyBackend(...)` directly as `root` (HLD Decision 7).
- `http://` and `https://` remain excluded from default string URI routing in
  `resolve_backend()` (`STOR-OPS-019`); `HttpProxyBackend` is always
  constructed explicitly and passed as a `StorageBackend` instance.

## Component Architecture & Public Exports (`kirin.auth.__all__`)

```text
┌───────────────────────────────────────────────────────────────────┐
│  Callers: Catalog(root, storage_options=...)                      │
│           Catalog(HttpProxyBackend(...))                          │
└───────────────┬───────────────────────────────┬───────────────────┘
                │ storage_options               │ StorageBackend
┌───────────────▼──────────────────┐ ┌──────────▼───────────────────┐
│  kirin.auth (zero obstore imports)│ │  kirin.auth.http_proxy      │
│  - types.py                      │ │  - HttpProxyBackend          │
│    VendorProviderKind,           │ │    (implements               │
│    TokenSource, HeadersSource,   │ │     StorageBackend over      │
│    parse_credential_expiry(),    │ │     Wire Protocol v1)        │
│    validate_ssl_context(),       │ │  - ProxyStreamReader         │
│    validate_http_header_value()  │ │  - presigned 307/302 fetch   │
│  - http_vendor.py                │ │    (fresh header-stripped    │
│    HttpCredentialProvider        │ │     request!)                │
│  - command.py                    │ └──────────────────────────────┘
│    CommandCredentialProvider     │
│  - presets.py                    │
│    r2_options / minio_options /  │
│    b2_options / s3_compatible_*  │
│  - cloud.py (lazy optional SDKs) │
│    aws_boto3_provider            │
│    google_auth_provider          │
│    azure_identity_provider       │
└──────────────────────────────────┘
```

`kirin.auth.__all__` (importable from `kirin.auth` without any optional extras
installed; `kirin.auth.cloud` functions perform lazy SDK imports when called):

- `VendorProviderKind`, `TokenSource`, `HeadersSource`, `ConditionalPutMode`,
  `CredentialCallable`
- `HttpCredentialProvider`, `CommandCredentialProvider`
- `s3_compatible_options`, `r2_options`, `minio_options`, `b2_options`
- `aws_boto3_provider`, `google_auth_provider`, `azure_identity_provider`
- `HttpProxyBackend`, `ProxyStreamReader`

## Shared Auth Types & Helpers (`kirin.auth.types`)

```python
VendorProviderKind: TypeAlias = Literal["s3", "gcs", "azure"]
ConditionalPutMode: TypeAlias = Literal["etag", "none"]
TokenSource: TypeAlias = str | Callable[[], str]
HeadersSource: TypeAlias = Mapping[str, str] | Callable[[], Mapping[str, str]]
CredentialCallable: TypeAlias = Callable[[], dict[str, Any]]

CREDENTIAL_REFRESH_MARGIN_SECONDS: float = 60.0
```

### Credential Return Shapes (verified against `obstore 0.12.1`)

All credential providers are zero-argument callables (`() -> dict[str, Any]`)
returning plain Python dicts matching `obstore`'s `S3Credential`,
`GCSCredential`, and `AzureCredential` TypedDicts:

| Target Provider | Returned Dict Keys |
| --- | --- |
| `"s3"` | `{"access_key_id": str, "secret_access_key": str, "token": str \| None, "expires_at": datetime \| None}` |
| `"gcs"` | `{"token": str, "expires_at": datetime \| None}` |
| `"azure"` (bearer) | `{"token": str, "expires_at": datetime \| None}` |
| `"azure"` (SAS) | `{"sas_token": str, "expires_at": datetime \| None}` |
| `"azure"` (key) | `{"access_key": str, "expires_at": datetime \| None}` |

### Shared Validation Helpers

- **`parse_credential_expiry(raw: Any) -> datetime | None`**:
  - Dedicated credential-expiry parser (distinct from manifest
    `parse_utc_timestamp`, which rejects `+00:00` offsets!).
  - Returns `None` when `raw is None`.
  - Accepts `str` ISO-8601 timestamps with `"Z"` OR explicit numeric offset
    (e.g., `"+00:00"`, `"-05:00"` — matching AWS STS / `credential_process`
    helpers) via `datetime.fromisoformat()`, normalizing to `timezone.utc`.
  - Rejects non-`str`, naive timestamps (`tzinfo is None`), leap seconds, or
    already-expired timestamps (`parsed <= utc_now()`) with `StorageAuthError`
    (prevents refresh livelocks when a broken vendor returns expired tokens).
- **`validate_ssl_context(ctx: ssl.SSLContext | None) -> ssl.SSLContext`**:
  - Returns `ssl.create_default_context()` when `ctx is None`.
  - Rejects any context with `ctx.verify_mode != ssl.CERT_REQUIRED` or
    `not ctx.check_hostname` with `StorageConfigError` (blocks silent TLS
    verification bypass).
- **`validate_http_header_value(name: str, value: str) -> tuple[str, str]`**:
  - Validates both `name` and `value` are `str` containing no `\r`, `\n`,
    NUL (`\x00`), or ASCII control characters (`ValueError` — prevents HTTP
    header injection).
- **`SingleFlightCredentialCache`**:
  - Small thread-safe helper (`threading.Lock`) used inside
    `HttpCredentialProvider`, `CommandCredentialProvider`, and
    `google_auth_provider` so concurrent threads share one refresh call.
  - Serves cached credentials while `expires_at` is more than
    `refresh_margin_seconds` (`60.0`s default) in the future, or for
    `cache_ttl_seconds` (optional fallback TTL when a vendor returns
    `expires_at=None`; if both `expires_at` and `cache_ttl_seconds` are `None`,
    the credential is treated as static/non-expiring until `invalidate()` or
    process exit, matching `obstore`'s documented `expires_at=None` semantics).

## Piece 1: `HttpCredentialProvider` (`kirin.auth.http_vendor`)

Pure-stdlib HTTPS client for enterprise credential-vending services (Okta /
WorkOS / HashiCorp Vault / internal STS brokers):

```python
CREDENTIAL_RESPONSE_MAX_BYTES: int = 65_536  # 64 KiB
DEFAULT_AUTH_TIMEOUT_SECONDS: float = 15.0

class HttpCredentialProvider:
    def __init__(
        self,
        url: str,
        *,
        provider: VendorProviderKind,
        method: Literal["GET", "POST"] = "POST",
        bearer_token: TokenSource | None = None,
        headers: HeadersSource | None = None,
        body: Mapping[str, Any] | None = None,
        timeout_seconds: float = DEFAULT_AUTH_TIMEOUT_SECONDS,
        cache_ttl_seconds: float | None = None,
        refresh_margin_seconds: float = CREDENTIAL_REFRESH_MARGIN_SECONDS,
        allow_http: bool = False,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None: ...

    def __call__(self) -> dict[str, Any]: ...
    def invalidate(self) -> None: ...

    def __repr__(self) -> str:
        """Return f'HttpCredentialProvider(url={sanitized!r}, provider={p!r})'."""
```

Contracts & security rules:

- **URL & method validation**:
  - `url` must use `https://` scheme; reject embedded `userinfo`, ANY query
    string, fragment, or non-HTTP(S) scheme with `StorageConfigError`.
  - Cleartext `http://` raises `StorageConfigError` unless `allow_http=True`,
    which emits `logger.warning("Insecure allow_http=True enabled on
    HttpCredentialProvider for {}", sanitized_url)`.
  - `method` must be `"GET"` or `"POST"` (`ValueError`). Reject `body is not
    None` combined with `method == "GET"` (`StorageConfigError`). When `body`
    is set for `"POST"`, serialize as UTF-8 JSON (`allow_nan=False`) with
    `Content-Type: application/json`.
  - `ssl_context` is always validated via `validate_ssl_context()` whenever
    `ssl_context is not None` (and defaults to `ssl.create_default_context()`).
  - `timeout_seconds` must be finite `int | float > 0` (`ValueError`).
  - `bearer_token` and all `headers` entries pass
    `validate_http_header_value()`.
- **No redirects**: Custom `HTTPRedirectHandler` rejects all `3xx` responses
  with `StorageAuthError` (never forwards bearer tokens or follows redirect
  targets).
- **Bounded strict JSON parsing**: Reads at most
  `CREDENTIAL_RESPONSE_MAX_BYTES + 1` bytes (`PayloadTooLargeError` if
  exceeded; HTTP error bodies are never read beyond `0` bytes — discarded
  immediately), parses via `parse_strict_json()`, validates required fields for
  `provider`, and parses `expires_at` / `Expiration` via
  `parse_credential_expiry()`. Malformed responses raise `StorageAuthError`.
- **Supported JSON response fields**:
  - `"s3"`: snake_case (`access_key_id`, `secret_access_key`, optional
    `token`/`session_token`, optional `expires_at`) OR AWS STS PascalCase
    (`AccessKeyId`, `SecretAccessKey`, optional `SessionToken`, optional
    `Expiration`).
  - `"gcs"`: `token` (or `access_token`), optional `expires_at`.
  - `"azure"`: exactly one of `token` (or `access_token`), `sas_token`, or
    `access_key`, plus optional `expires_at`.
- **Error & secret hygiene**: HTTP `401`/`403` -> `StorageAuthError`; other
  HTTP/socket/TLS/timeout errors -> `StorageError` (scrubbed via
  `scrub_error_text()` and raised `from None`). Never logs bearer tokens,
  headers, bodies, or returned credentials. Note: socket timeout applies per
  I/O operation (slow-loris drip protection relies on semi-trusted vendor
  endpoints).

## Piece 2: `CommandCredentialProvider` (`kirin.auth.command`)

Pure-stdlib external credential helper (compatible with AWS
`credential_process`, 1Password CLI, Vault CLI, or corporate SSO wrappers):

```python
COMMAND_OUTPUT_MAX_BYTES: int = 65_536  # 64 KiB
DEFAULT_COMMAND_TIMEOUT_SECONDS: float = 30.0

class CommandCredentialProvider:
    def __init__(
        self,
        command: Sequence[str],
        *,
        provider: VendorProviderKind,
        timeout_seconds: float = DEFAULT_COMMAND_TIMEOUT_SECONDS,
        env: Mapping[str, str] | None = None,
        inherit_env: bool = True,
        cache_ttl_seconds: float | None = None,
        refresh_margin_seconds: float = CREDENTIAL_REFRESH_MARGIN_SECONDS,
    ) -> None: ...

    def __call__(self) -> dict[str, Any]: ...
    def invalidate(self) -> None: ...

    def __repr__(self) -> str:
        """Show resolved executable basename/path and provider only (never args/env)."""
```

Contracts & security rules:

- **Strict `shell=False` & executable resolution**:
  - Reject bare `str` or `bytes` for `command` with `TypeError`.
  - Reject empty `command` or any non-`str`, empty, or NUL-containing element
    with `ValueError`.
  - Resolve `command[0]` at construction: if `Path(command[0]).is_absolute()`,
    verify it exists and is a regular executable file; otherwise resolve once
    via `shutil.which(command[0])` (excluding current working directory `.` on
    Windows) and store the resolved absolute path (raising `StorageConfigError`
    if not found), logging the resolved executable path at `DEBUG`.
- **Environment semantics**:
  - When `inherit_env=True` (default): builds child env by copying `os.environ`
    and merging `env` on top (documented: child inherits parent environment
    variables; set `inherit_env=False` with explicit `env` for strict
    isolation).
  - When `inherit_env=False`: passes only `dict(env or {})`.
- **Truly bounded subprocess I/O (zero unbounded RAM buffering)**:
  - Launches `subprocess.Popen([resolved_exe, *args], shell=False,
    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    env=child_env)`. (Redirecting `stderr=subprocess.DEVNULL` guarantees stderr
    can neither fill a pipe buffer/RAM nor leak helper debug secrets into
    exceptions!)
  - Reads from `proc.stdout` incrementally in small chunks (enforcing the total
    `timeout_seconds` deadline via `selectors` on POSIX or a reader thread on
    Windows) up to `COMMAND_OUTPUT_MAX_BYTES + 1` bytes:
    - If output exceeds `COMMAND_OUTPUT_MAX_BYTES`: immediately `proc.kill()`
      and `proc.wait()` (no zombies), raising `PayloadTooLargeError`.
    - If `timeout_seconds` expires: immediately `proc.kill()` and `proc.wait()`,
      raising `StorageAuthError("Credential command timed out")`.
    - If `proc.returncode != 0`: raises
      `StorageAuthError(f"Credential command exited with status {proc.returncode}")`
      — **never** embeds any byte of stdout or stderr in the exception or logs!
- **Schema compatibility**: Parses bounded `stdout` via `parse_strict_json()`.
  When `provider == "s3"`, accepts AWS `credential_process` Version 1 format
  (`"Version": 1`, rejecting any other `Version` value with `StorageAuthError`)
  as well as snake_case S3 fields; `"gcs"` and `"azure"` use the same schemas
  as Piece 1, with `parse_credential_expiry()` and `SingleFlightCredentialCache`.

## Piece 3: S3-Compatible Option Presets (`kirin.auth.presets`)

Pure-stdlib builders returning plain `dict[str, Any]` verified against
`obstore 0.12.1` `S3Store` / `from_url`:

```python
def s3_compatible_options(
    endpoint: str,
    *,
    access_key_id: str | None = None,
    secret_access_key: str | None = None,
    session_token: str | None = None,
    credential_provider: CredentialCallable | None = None,
    region: str = "us-east-1",
    allow_http: bool = False,
    virtual_hosted_style_request: bool = False,
    conditional_put: ConditionalPutMode = "etag",
) -> dict[str, Any]: ...

def r2_options(
    account_id: str,
    *,
    access_key_id: str | None = None,
    secret_access_key: str | None = None,
    session_token: str | None = None,
    credential_provider: CredentialCallable | None = None,
    jurisdiction: Literal["default", "eu", "fedramp"] = "default",
    conditional_put: ConditionalPutMode = "etag",
) -> dict[str, Any]: ...

def minio_options(
    endpoint: str,
    *,
    access_key_id: str | None = None,
    secret_access_key: str | None = None,
    session_token: str | None = None,
    credential_provider: CredentialCallable | None = None,
    region: str = "us-east-1",
    allow_http: bool = False,
    conditional_put: ConditionalPutMode = "etag",
) -> dict[str, Any]: ...

def b2_options(
    region: str,
    *,
    access_key_id: str | None = None,
    secret_access_key: str | None = None,
    session_token: str | None = None,
    credential_provider: CredentialCallable | None = None,
    conditional_put: ConditionalPutMode = "etag",
) -> dict[str, Any]: ...
```

Exact rules & returned `storage_options` keys (verified on `obstore 0.12.1`):

| Returned Key | Set By | Description |
| --- | --- | --- |
| `endpoint` | All presets | Validated HTTPS (or HTTP when `allow_http=True`) endpoint URL |
| `region` | All presets | `"auto"` for R2, validated region for B2, caller `region` for MinIO/S3-compatible |
| `virtual_hosted_style_request` | All presets | `False` (path-style default for R2/MinIO/B2; configurable on `s3_compatible_options`) |
| `conditional_put` | All presets | `"etag"` by default (required for CAS; callers must verify third-party endpoints via `Catalog.verify_cas()`) |
| `access_key_id`, `secret_access_key`, optional `session_token` | When static keys passed | Mutually exclusive with `credential_provider`; both key ID and secret required together |
| `credential_provider` | When callable passed | Mutually exclusive with static keys |
| `client_options` | When `allow_http=True` | `{"allow_http": True}` (accompanied by `logger.warning`) |

Validation rules:

- Reject passing both static credentials (`access_key_id`/`secret_access_key`/
  `session_token`) AND `credential_provider` with `StorageConfigError`; reject
  setting only one of `access_key_id` or `secret_access_key` (`StorageConfigError`).
- Reject `conditional_put` not in `("etag", "none")` (`ValueError`); emit
  `logger.warning` if `conditional_put == "none"` (warns CAS writes will fail).
- Reject embedded `userinfo`, query, or fragment in `endpoint`
  (`StorageConfigError`); require `https://` unless `allow_http=True`.
- `r2_options`: validates `account_id` against
  `re.fullmatch(r"[A-Za-z0-9_-]{1,64}", account_id)` (`StorageConfigError`);
  maps `jurisdiction`:
  - `"default"` -> `https://{account_id}.r2.cloudflarestorage.com`
  - `"eu"` -> `https://{account_id}.eu.r2.cloudflarestorage.com`
  - `"fedramp"` -> `https://{account_id}.fedramp.r2.cloudflarestorage.com`
- `b2_options`: validates `region` against `re.fullmatch(r"[a-z0-9-]+", region)`
  (`StorageConfigError`) -> `https://s3.{region}.backblazeb2.com`.

## Piece 4: Optional Cloud SDK Bridges (`kirin.auth.cloud`)

Optional extras in `pyproject.toml` (core `[project.dependencies]` remains
strictly `obstore` and `loguru`):

```toml
[project.optional-dependencies]
aws = ["boto3>=1.35"]
gcp = ["google-auth>=2.35", "requests>=2.32"]
azure = ["azure-identity>=1.19"]
all-auth = [
    "boto3>=1.35",
    "google-auth>=2.35",
    "requests>=2.32",
    "azure-identity>=1.19",
]
```

Factory functions (zero `obstore` imports; lazy SDK import inside each factory
raising `ImportError` with `pip install kirin[...]` guidance when missing):

```python
def aws_boto3_provider(
    *,
    profile: str | None = None,
    region: str | None = None,
    role_arn: str | None = None,
    role_session_name: str = "kirin-session",
    external_id: str | None = None,
    duration_seconds: int = 3600,
    session: Any | None = None,
) -> CredentialCallable: ...

def google_auth_provider(
    *,
    credentials: Any | None = None,
    scopes: Sequence[str] = (
        "https://www.googleapis.com/auth/devstorage.read_write",
    ),
    impersonate_service_account: str | None = None,
    lifetime_seconds: int = 3600,
) -> CredentialCallable: ...

def azure_identity_provider(
    *,
    credential: Any | None = None,
    scopes: Sequence[str] = ("https://storage.azure.com/.default",),
) -> CredentialCallable: ...
```

Exact behavior:

- **`aws_boto3_provider`**:
  - Rejects passing both `session` and `profile` with `StorageConfigError`.
  - Validates `duration_seconds` in `[900, 43200]` (`ValueError`).
  - Without `role_arn`: resolves `session.get_credentials()` (raising
    `StorageAuthError` if `None`), returns frozen S3 credential dict. Reads
    `getattr(creds, "_expiry_time", None)` when present (normalized to UTC;
    falls back cleanly to `None` if unavailable in a future `botocore` release,
    in which case `obstore` caches until 403/restart).
  - With `role_arn`: calls STS `assume_role(...)` inside
    `SingleFlightCredentialCache`, returning temporary S3 credentials with
    UTC `expires_at` (`Expiration`).
- **`google_auth_provider`**:
  - Uses caller's `credentials` or `google.auth.default(scopes=list(scopes))`
    (wrapping in `impersonated_credentials.Credentials` when
    `impersonate_service_account` is set).
  - Guards `creds.refresh(Request())` with `SingleFlightCredentialCache`
    (`threading.Lock` — essential because `google.auth` `Credentials.refresh()`
    is not thread-safe!).
  - Converts `creds.expiry` safely to timezone-aware UTC:
    `creds.expiry.replace(tzinfo=timezone.utc)` when naive, or
    `creds.expiry.astimezone(timezone.utc)` when aware (`None` if `None`).
- **`azure_identity_provider`**:
  - Uses caller's `credential` (e.g., `DeviceCodeCredential`,
    `InteractiveBrowserCredential`, `ClientSecretCredential`,
    `DefaultAzureCredential`) or constructs `DefaultAzureCredential()`.
  - Calls `access_token = cred.get_token(*scopes)` and returns
    `{"token": access_token.token, "expires_at":
    datetime.fromtimestamp(access_token.expires_on, tz=timezone.utc)}`.
- All three wrap SDK exceptions into scrubbed `StorageAuthError` (`from None`)
  and provide redacted `__repr__`.

## Piece 5: `HttpProxyBackend` & Wire Protocol v1 (`kirin.auth.http_proxy`)

Constants:

- `DEFAULT_PROXY_TIMEOUT_SECONDS: float = 60.0`
- `LIST_PAGE_MAX_BYTES: int = 16 * 1024 * 1024` (16 MiB raw response cap per
  list page)
- `LIST_MAX_PAGES: int = 10_000`
- `LIST_MAX_ITEMS: int = 1_000_000`
- `LIST_MAX_CURSOR_BYTES: int = 4_096` (4 KiB)
- `MAX_HEADER_TOKEN_LEN: int = 1_024` (1 KiB cap on received `ETag` and
  `X-Kirin-Version`)

### ETag & Version Header Normalization

- When reading `ETag` from proxy responses: strip leading `W/` (if any) and
  surrounding double quotes (`"`), reject `"`, `\`, control/bidi characters,
  and length `> MAX_HEADER_TOKEN_LEN` (`StorageError`), and store the
  normalized bare token in `ObjectVersion.e_tag` (empty -> `None`).
- Received `X-Kirin-Version` headers are likewise validated free of
  control/bidi characters and length `<= MAX_HEADER_TOKEN_LEN` (`StorageError`).
- At `put_if_match` entry (before any I/O): validate outbound
  `expected_version.e_tag` (reject `"`, `\`, control/bidi chars, or length
  `> MAX_HEADER_TOKEN_LEN` with `ValueError`) and `expected_version.version`
  (reject control/bidi chars or length `> MAX_HEADER_TOKEN_LEN` with
  `ValueError`), then send `If-Match: "{e_tag}"` (re-quoted per RFC 9110) and
  `X-Kirin-If-Version: {version}` when set.

### Wire Protocol v1 Contract

All paths are relative to `base_url` (validated: `https://` unless
`allow_http=True`, zero embedded `userinfo`, query, or fragment, trailing `/`
stripped, preserving any path prefix). Key segments are percent-encoded
individually (`urllib.parse.quote(seg, safe="")`) joined by `/`. Query params
(`prefix`, `cursor`) are always encoded via `urllib.parse.urlencode()`.

Client sends `X-Kirin-Protocol-Version: 1`, `Authorization: Bearer <token>`
(when `token_provider` is set), and validated caller `headers` on every proxy
request.

| `StorageBackend` Method | HTTP Request | Success Response | Error / Edge Behavior |
| --- | --- | --- | --- |
| `head(key)` / `exists(key)` | `HEAD /v1/objects/{key}` | `200` with `Content-Length`, `Last-Modified` (RFC 7231 or ISO-8601 UTC), `ETag`, optional `X-Kirin-Version` | `404` -> `ObjectNotFoundError` (`exists` -> `False`) |
| `get_bytes(key, *, max_bytes=None)` | `GET /v1/objects/{key}` | `200` body + headers (or opt-in `307`/`302` presigned fetch) | Streams up to `max_bytes + 1` bytes, aborting connection with `PayloadTooLargeError` before buffering if `Content-Length` or streamed bytes exceed `max_bytes` (including after redirect); `404` -> `ObjectNotFoundError` |
| `get_stream(key, *, chunk_size=DEFAULT_CHUNK_SIZE)` | `GET /v1/objects/{key}` | `200` streamed body in `chunk_size` reads (0-byte yields zero chunks) | `404` -> `ObjectNotFoundError`; mid-stream socket error -> `StorageError` |
| `open_reader(key, *, buffer_size=DEFAULT_BUFFER_SIZE, size=None)` | `HEAD` (when `size is None`) + `GET /v1/objects/{key}` with `Range: bytes={start}-{end}` | `206 Partial Content` (or `200` full body) | See exact Range & 0-byte rules below |
| `put_if_absent(key, data, *, chunk_size=DEFAULT_CHUNK_SIZE)` | `PUT /v1/objects/{key}` with `If-None-Match: *` (`Content-Length` for `bytes`; HTTP/1.1 `Transfer-Encoding: chunked` for `Iterable[bytes]`) | `200`/`201` with `ETag`, optional `X-Kirin-Version` | `409`/`412` -> `ObjectAlreadyExistsError`; mid-stream iterator error closes TCP socket without sending `0\r\n\r\n` and propagates original exception |
| `put_if_match(key, data, expected_version)` | `PUT /v1/objects/{key}` with `Content-Length`, `If-Match: "{e_tag}"` and/or `X-Kirin-If-Version: {version}` | `200`/`201` with new `ETag`, optional `X-Kirin-Version` | `404`/`409`/`412` -> `PreconditionFailedError`; `501` -> `StorageNotSupportedError` |
| `delete(key, *, missing_ok=True)` | `DELETE /v1/objects/{key}` | `200`/`204` | `404` -> no-op if `missing_ok=True`, else `ObjectNotFoundError` |
| `delete_many(keys, *, missing_ok=True)` | `POST /v1/delete-many` JSON `{"keys": [...]}` (empty `keys` -> zero HTTP requests; chunked `<= 1000` keys) | `204` (all deleted) or `200` JSON (`<= LIST_PAGE_MAX_BYTES`) `{"deleted": [...], "missing": [...]}` | When `missing_ok=False` and `missing` is non-empty -> `ObjectNotFoundError` naming `missing[0]`; response `> LIST_PAGE_MAX_BYTES` -> `PayloadTooLargeError` |
| `list_prefix(prefix="")` | `GET /v1/list?{urlencode(prefix, cursor)}` | `200` JSON (`<= LIST_PAGE_MAX_BYTES`) `{"objects": [...], "next_cursor": str \| null}` | Paginates with `seen_cursors` set, `LIST_MAX_PAGES`, `LIST_MAX_ITEMS`, `LIST_MAX_CURSOR_BYTES`; enforces `matches_segment_prefix` & `is_internal_hidden_path` from `kirin.storage.layout` |
| `list_with_delimiter(prefix="")` | `GET /v1/list-delimiter?{urlencode(prefix, cursor)}` | `200` JSON (`<= LIST_PAGE_MAX_BYTES`) `{"common_prefixes": [...], "objects": [...], "next_cursor": str \| null}` | Paginates with same bounds/cycle checks; strips trailing `/` from `common_prefixes`, filters both `common_prefixes` and `objects` via `matches_segment_prefix` & `is_internal_hidden_path`, and deduplicates in sorted order across pages |

### `ProxyStreamReader` & `open_reader` Range Semantics

`ProxyStreamReader(io.RawIOBase)` implements `read`, `readinto`, `readline`,
`seek`, `tell`, `readable() -> True`, `seekable() -> True`,
`writable() -> False`, `close()`, wrapped in `io.BufferedReader(...,
buffer_size=buffer_size)` inside a context manager:

1. **Size determination**:
   - If `size is None`: call `HEAD /v1/objects/{key}` (`ObjectNotFoundError` on
     `404`) to obtain `total_size = info.size`.
   - If `size is not None`: validate `type(size) is int and size >= 0`
     (`ValueError`) and set `total_size = size`.
2. **0-byte objects and 0-byte reads**: When `total_size == 0`,
   `pos >= total_size`, or `requested == 0`, `read()` returns `b""` immediately
   with **zero** HTTP `Range` requests (never triggers HTTP `416` on empty
   blobs).
3. **Range window math**: On non-empty read at offset `pos < total_size`,
   compute `end = min(pos + max(requested, buffer_size), total_size) - 1` and
   issue `GET /v1/objects/{key}` with `Range: bytes={pos}-{end}`:
   - `206 Partial Content`: verify `Content-Range` starts at `pos` (else
     `StorageError`), read at most `end - pos + 1` bytes, advance `pos`.
   - `200 OK` (server ignored `Range`): stream-discard the first `pos` bytes in
     chunks (never buffering the whole object), read at most
     `min(end - pos + 1, total_size - pos)` bytes, close the connection, and
     advance `pos`.
   - **Short read** (the body ends before `end - pos + 1` bytes arrive in
     either the `206` or `200` branch, or before `pos` bytes are discarded in
     the `200` branch): raise `StorageError`. `http.client` returns `b""`
     quietly on a dropped connection, so without this guard a truncated range
     would look like a short file.
   - `416 Range Not Satisfiable` (e.g., caller-supplied `size` exceeded true
     object size): raise `StorageError` (matching `STOR-OPS-038`).
   - `404 Not Found`: raise `ObjectNotFoundError`.
4. Unverified range reads: matches `STOR-OPS-040` (no whole-blob SHA-256).

### Presigned Redirect Security Rule (`allow_presigned_redirects`)

- Default `allow_presigned_redirects=False`: any `3xx` proxy response raises
  `StorageError`.
- When `allow_presigned_redirects=True`:
  - Allowed ONLY on `GET` (`get_bytes`, `get_stream`, `open_reader`) for
    `307` / `302` with an absolute `https://` `Location` URL (or `http://` only
    when `allow_http=True`), zero embedded `userinfo` (`StorageError` if
    present), max **1** hop.
  - `allowed_redirect_hosts`: **required** whenever
    `allow_presigned_redirects=True` (omitting it raises `StorageConfigError`
    to prevent SSRF). Rejects bare `str`/`bytes` (`TypeError`) and empty or
    dot-only entries (`StorageConfigError`). Normalizes entries and target host
    lowercase without trailing `.`, matching ONLY exact host or DNS
    label-boundary suffix (`host == norm or host.endswith("." + norm)`),
    raising `StorageError` on mismatch.
  - **Complete header stripping**: the redirected fetch builds a **fresh
    request carrying ZERO proxy or caller headers** (no `Authorization`, no
    `X-Kirin-Protocol-Version`, no `Cookie`, no custom caller `headers`) —
    forwarding ONLY `Range` when issuing a range read! Always uses the
    validated `ssl_context` for HTTPS redirect targets.
  - Metadata headers (`ETag`, `X-Kirin-Version`, `Last-Modified`) are preserved
    from the `307` response when absent on the redirected data response.

### `HttpProxyBackend` Class Signature & Protocol Conformance

```python
class HttpProxyBackend:
    """Pure-stdlib HTTPS StorageBackend over Kirin Wire Protocol v1."""

    def __init__(
        self,
        base_url: str,
        *,
        token_provider: TokenSource | None = None,
        headers: HeadersSource | None = None,
        timeout_seconds: float = DEFAULT_PROXY_TIMEOUT_SECONDS,
        allow_http: bool = False,
        allow_presigned_redirects: bool = False,
        allowed_redirect_hosts: Collection[str] | None = None,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None: ...

    @property
    def root_uri(self) -> str:
        """Sanitized base_url (no userinfo, query, fragment, or trailing slash)."""
        ...

    def __repr__(self) -> str:
        """Return f'HttpProxyBackend(root_uri={self.root_uri!r})'."""
        ...
```

- **Entry & TLS validation**: Constructor calls `validate_ssl_context()`
  whenever `ssl_context is not None` (defaulting to
  `ssl.create_default_context()`). Every method validates `key` via
  `validate_storage_key()`, `prefix` via `validate_storage_prefix()`,
  `chunk_size`/`buffer_size` in `[1, MAX_CHUNK_SIZE]`, `max_bytes >= 1`,
  `size >= 0`, and non-empty `ObjectVersion` at entry to `put_if_match()`
  (exact parity with `ObstoreBackend`).
- **Connection model**: Opens a fresh `http.client.HTTPSConnection` /
  `HTTPConnection` per operation (thread-safe across concurrent `Catalog` /
  `Dataset` callers; always closed in `finally`).
- **Warning on `allow_http=True`**: Emits `logger.warning` naming
  `allow_http=True` and sanitized `root_uri` (explicitly noting cleartext
  bearer token risk when `token_provider` is also set).
- **Error body hygiene & JSON parsing**: Never buffers unbounded error bodies
  (discards 4xx/5xx bodies cleanly). Translates any `CorruptManifestError` /
  `UnsupportedFormatError` / `ValueError` / `UnicodeDecodeError` from
  `parse_strict_json()` on proxy list/delete responses into `StorageError`
  (scrubbed, `from None`). Maps HTTP `400` to `InvalidPathError` ONLY when the
  response header `X-Kirin-Error` equals `"invalid_path"`, otherwise
  `StorageError`.

## Error Handling

Reuses existing `kirin.exceptions` classes (zero new exception types):

| Condition | Exception |
| --- | --- |
| Non-HTTPS URL/endpoint without `allow_http=True`, embedded `userinfo`/query/fragment, `GET` with `body`, invalid `ssl_context`, invalid preset account/region, mutually exclusive preset args, missing command executable, both `session` and `profile` | `StorageConfigError` |
| Bare `str`/`bytes` for `CommandCredentialProvider(command=...)` or `allowed_redirect_hosts` | `TypeError` |
| Empty/invalid `command` elements, invalid `timeout_seconds <= 0`, invalid `provider`, invalid `duration_seconds`, invalid `conditional_put`, CR/LF/NUL in headers or bearer token, invalid `chunk_size`/`buffer_size`/`max_bytes`/`size`, empty `ObjectVersion` | `ValueError` |
| HTTP `401`/`403`, redirect on credential vendor, non-zero command exit / timeout, malformed/expired credential payload, unknown `Version != 1`, missing SDK credentials | `StorageAuthError` |
| Credential response or command stdout > `64 KiB`, `get_bytes` > `max_bytes`, list page > `16 MiB`, HTTP `413` | `PayloadTooLargeError` |
| Proxy HTTP `404` (`head`/`get`/`delete(missing_ok=False)`), `delete_many(missing_ok=False)` with non-empty `missing` | `ObjectNotFoundError` |
| Proxy HTTP `409`/`412` on `put_if_absent` | `ObjectAlreadyExistsError` |
| Proxy HTTP `404`/`409`/`412` on `put_if_match` | `PreconditionFailedError` |
| Proxy HTTP `501` | `StorageNotSupportedError` |
| Client-side invalid key/prefix, or proxy HTTP `400` with `X-Kirin-Error: invalid_path` | `InvalidPathError` |
| Missing optional cloud SDK (`boto3`, `google-auth`, `azure-identity`) | `ImportError` |
| Proxy HTTP `400` (other), `416`, `5xx`, `3xx` when redirects disabled, disallowed redirect host, malformed proxy JSON, invalid `ETag`/`X-Kirin-Version` header, pagination cursor cycle/limit overflow, network/TLS/timeout error | `StorageError` |

## Dependencies

- **Core (zero new required dependencies)**: `kirin.storage` (`StorageBackend`,
  `types`, `layout`, `sanitize`, `canonical_json`), `kirin.exceptions`,
  `loguru`, and Python standard library (`collections.abc`, `contextlib`,
  `datetime`, `http.client`, `io`, `json`, `math`, `os`, `pathlib`, `re`,
  `selectors`, `shutil`, `ssl`, `subprocess`, `sys`, `threading`, `time`,
  `typing`, `urllib.parse`, `urllib.request`).
- **Optional extras** (lazy imports inside `kirin.auth.cloud` only):
  `boto3` (`kirin[aws]`), `google-auth` + `requests` (`kirin[gcp]`),
  `azure-identity` (`kirin[azure]`).

## Related Documents

- [High-Level Design](../../high-level-design.md)
- [Storage Backend & On-Disk Format LLD](../storage-backend/LLD.md)
- [Python Library API LLD](../python-api/LLD.md)
- [Credential Providers EARS](./credential-providers-EARS.md)
- [HTTP Proxy Backend EARS](./http-proxy-backend-EARS.md)
- [Auth Security EARS](./auth-security-EARS.md)
