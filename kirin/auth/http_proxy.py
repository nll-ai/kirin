"""Pure-stdlib HTTPS StorageBackend implementing Kirin Wire Protocol v1.

@spec AUTH-PRXY-001, AUTH-PRXY-002, AUTH-PRXY-003, AUTH-PRXY-004,
      AUTH-PRXY-010, AUTH-PRXY-011, AUTH-PRXY-012, AUTH-PRXY-013,
      AUTH-PRXY-014, AUTH-PRXY-015, AUTH-PRXY-016, AUTH-PRXY-017,
      AUTH-PRXY-020, AUTH-PRXY-021, AUTH-PRXY-022, AUTH-PRXY-023,
      AUTH-SEC-001, AUTH-SEC-002, AUTH-SEC-003, AUTH-SEC-004, AUTH-SEC-005,
      AUTH-SEC-006, AUTH-SEC-007, AUTH-SEC-008, AUTH-SEC-009, AUTH-SEC-011
"""

from __future__ import annotations

import email.utils
import http.client
import io
import json
import ssl
import unicodedata
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, BinaryIO
from urllib.parse import quote, urlencode, urlsplit

from loguru import logger

from kirin.auth.types import (
    HeadersSource,
    TokenSource,
    resolve_headers_source,
    resolve_token_source,
    validate_http_url,
    validate_positive_timeout,
    validate_ssl_context,
)
from kirin.exceptions import (
    CorruptManifestError,
    InvalidPathError,
    ObjectAlreadyExistsError,
    ObjectNotFoundError,
    PayloadTooLargeError,
    PreconditionFailedError,
    StorageAuthError,
    StorageConfigError,
    StorageError,
    StorageNotSupportedError,
    UnsupportedFormatError,
)
from kirin.storage.canonical_json import parse_strict_json, utc_now
from kirin.storage.layout import (
    FORBIDDEN_UNICODE_CATEGORIES,
    is_internal_hidden_path,
    matches_segment_prefix,
    validate_storage_key,
    validate_storage_prefix,
)
from kirin.storage.sanitize import scrub_error_text
from kirin.storage.types import (
    DEFAULT_BUFFER_SIZE,
    DEFAULT_CHUNK_SIZE,
    MAX_CHUNK_SIZE,
    GetResponse,
    ListDelimiterResult,
    ObjectInfo,
    ObjectVersion,
)

DEFAULT_PROXY_TIMEOUT_SECONDS: float = 60.0
LIST_PAGE_MAX_BYTES: int = 16 * 1024 * 1024  # 16 MiB
LIST_MAX_PAGES: int = 10_000
LIST_MAX_ITEMS: int = 1_000_000
LIST_MAX_CURSOR_BYTES: int = 4_096
MAX_HEADER_TOKEN_LEN: int = 1_024
DELETE_BATCH_SIZE: int = 1000
DISCARD_CHUNK_SIZE: int = 65_536


def validate_chunk_bound(value: Any, *, name: str) -> int:
    """Validate chunk_size or buffer_size is an exact int in [1, MAX_CHUNK_SIZE]."""
    if type(value) is not int or value < 1 or value > MAX_CHUNK_SIZE:
        raise ValueError(f"{name} must be an int in [1, {MAX_CHUNK_SIZE}]")
    return value


def validate_token_chars(
    value: str,
    *,
    label: str,
    forbid_quotes: bool,
    error_cls: type[Exception],
) -> str:
    """Validate ETag / version token length and absence of control/bidi/quote chars."""
    if len(value) > MAX_HEADER_TOKEN_LEN:
        raise error_cls(f"{label} exceeds {MAX_HEADER_TOKEN_LEN} characters")
    for ch in value:
        if forbid_quotes and ch in ('"', "\\"):
            raise error_cls(f"{label} contains forbidden quote/escape character")
        if unicodedata.category(ch) in FORBIDDEN_UNICODE_CATEGORIES:
            raise error_cls(f"{label} contains forbidden control/format character")
    return value


def normalize_received_etag(raw: str | None) -> str | None:
    """Strip W/ and outer quotes from received ETag and validate token safety."""
    if raw is None:
        return None
    cleaned = raw.strip()
    if cleaned.startswith("W/"):
        cleaned = cleaned[2:].strip()
    if len(cleaned) >= 2 and cleaned.startswith('"') and cleaned.endswith('"'):
        cleaned = cleaned[1:-1]
    if cleaned == "":
        return None
    return validate_token_chars(
        cleaned, label="ETag", forbid_quotes=True, error_cls=StorageError
    )


def normalize_received_version(raw: str | None) -> str | None:
    """Validate received X-Kirin-Version header token."""
    if raw is None:
        return None
    cleaned = raw.strip()
    if cleaned == "":
        return None
    return validate_token_chars(
        cleaned,
        label="X-Kirin-Version",
        forbid_quotes=False,
        error_cls=StorageError,
    )


def parse_http_timestamp(raw: str | None) -> datetime:
    """Parse RFC 7231 or ISO-8601 UTC Last-Modified timestamp (fallback utc_now)."""
    if not raw:
        return utc_now()
    cleaned = raw.strip()
    try:
        iso = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
        dt = datetime.fromisoformat(iso)
        return (
            dt.astimezone(timezone.utc)
            if dt.tzinfo is not None
            else dt.replace(tzinfo=timezone.utc)
        )
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(cleaned)
        return (
            dt.astimezone(timezone.utc)
            if dt.tzinfo is not None
            else dt.replace(tzinfo=timezone.utc)
        )
    except Exception:
        return utc_now()


def encode_object_path(base_path: str, key: str) -> str:
    """Build /<base_path>/v1/objects/<quoted_key_segments>."""
    quoted = "/".join(quote(seg, safe="") for seg in key.split("/"))
    prefix = base_path.rstrip("/")
    return f"{prefix}/v1/objects/{quoted}"


def validate_redirect_host_allowlist(
    hosts: Collection[str] | None,
) -> tuple[str, ...] | None:
    """Validate allowed_redirect_hosts rejecting bare str/bytes and empty entries."""
    if hosts is None:
        return None
    if isinstance(hosts, (str, bytes)):
        raise TypeError(
            "allowed_redirect_hosts must be a collection of host strings, "
            "not a bare str or bytes"
        )
    normalized: list[str] = []
    for entry in hosts:
        if type(entry) is not str:
            raise StorageConfigError(
                f"allowed_redirect_hosts entries must be str, got {type(entry).__name__}"
            )
        clean = entry.strip().lower().lstrip(".").rstrip(".")
        if not clean or any(c.isspace() or ord(c) < 32 for c in clean):
            raise StorageConfigError(f"Invalid allowed_redirect_hosts entry: {entry!r}")
        normalized.append(clean)
    if not normalized:
        raise StorageConfigError("allowed_redirect_hosts cannot be empty")
    return tuple(normalized)


def host_matches_allowlist(host: str, allowlist: tuple[str, ...]) -> bool:
    """Match exact hostname or DNS label-boundary suffix."""
    norm_host = host.lower().rstrip(".")
    for suffix in allowlist:
        if norm_host == suffix or norm_host.endswith("." + suffix):
            return True
    return False


def open_http_connection(
    url_parts: Any,
    *,
    timeout: float,
    ssl_context: ssl.SSLContext,
) -> http.client.HTTPConnection:
    """Open a fresh HTTP or HTTPS connection for parsed urlsplit parts."""
    scheme = url_parts.scheme.lower()
    host = url_parts.hostname
    if not host:
        raise StorageError("Target URL missing hostname")
    port = url_parts.port
    if scheme == "https":
        return http.client.HTTPSConnection(
            host, port=port, timeout=timeout, context=ssl_context
        )
    return http.client.HTTPConnection(host, port=port, timeout=timeout)


class ProxyStreamReader(io.RawIOBase):
    """Seekable Range-based RawIOBase reader over HttpProxyBackend."""

    def __init__(
        self,
        backend: HttpProxyBackend,
        key: str,
        *,
        buffer_size: int,
        size: int | None,
    ) -> None:
        self.backend = backend
        self.key = key
        self.buffer_size = buffer_size
        self.pos = 0
        if size is None:
            info = backend.head(key)
            self.total_size = info.size
        else:
            self.total_size = size

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def writable(self) -> bool:
        return False

    def tell(self) -> int:
        return self.pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            target = offset
        elif whence == io.SEEK_CUR:
            target = self.pos + offset
        elif whence == io.SEEK_END:
            target = self.total_size + offset
        else:
            raise ValueError(f"Invalid whence: {whence}")
        if target < 0:
            raise ValueError("Cannot seek to negative position")
        self.pos = target
        return self.pos

    def read(self, size: int = -1) -> bytes:
        if self.total_size == 0 or self.pos >= self.total_size or size == 0:
            return b""
        remaining = self.total_size - self.pos
        requested = remaining if (size is None or size < 0) else min(size, remaining)
        window = min(max(requested, self.buffer_size), remaining)
        start = self.pos
        end = start + window - 1

        data = self.backend.fetch_range(self.key, start=start, end=end)
        chunk = data[:requested]
        self.pos += len(chunk)
        return chunk

    def readinto(self, b: Any) -> int:
        view = memoryview(b).cast("B")
        data = self.read(len(view))
        n = len(data)
        view[:n] = data
        return n


class HttpProxyBackend:
    """Pure-stdlib HTTPS StorageBackend implementing Kirin Wire Protocol v1."""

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
    ) -> None:
        if type(allow_http) is not bool:
            raise ValueError("allow_http must be a bool")
        if type(allow_presigned_redirects) is not bool:
            raise ValueError("allow_presigned_redirects must be a bool")

        self.normalized_base_url, self.sanitized_root_uri = validate_http_url(
            base_url, allow_http=allow_http, component="HttpProxyBackend"
        )
        if allow_http and token_provider is not None:
            logger.warning(
                "HttpProxyBackend sending bearer token over cleartext HTTP to {}",
                self.sanitized_root_uri,
            )

        self.base_parts = urlsplit(self.normalized_base_url)
        self.timeout_seconds = validate_positive_timeout(timeout_seconds)
        self.allow_http = allow_http
        self.allow_presigned_redirects = allow_presigned_redirects
        if allow_presigned_redirects and allowed_redirect_hosts is None:
            raise StorageConfigError(
                "allow_presigned_redirects=True requires an explicit "
                "allowed_redirect_hosts allowlist to prevent SSRF"
            )
        self.allowed_redirect_hosts = validate_redirect_host_allowlist(
            allowed_redirect_hosts
        )
        self.ssl_context = validate_ssl_context(ssl_context)

        # Fail fast on static CRLF headers/token
        if isinstance(token_provider, str):
            resolve_token_source(token_provider)
        if isinstance(headers, Mapping):
            resolve_headers_source(headers)

        self.token_provider = token_provider
        self.extra_headers = headers

    @property
    def root_uri(self) -> str:
        """Sanitized base_url without userinfo, query, fragment, or trailing slash."""
        return self.sanitized_root_uri

    def __repr__(self) -> str:
        return f"HttpProxyBackend(root_uri={self.sanitized_root_uri!r})"

    def build_proxy_headers(
        self, extra: Mapping[str, str] | None = None
    ) -> dict[str, str]:
        """Build validated headers for a proxy request."""
        req_headers = resolve_headers_source(self.extra_headers)
        req_headers["X-Kirin-Protocol-Version"] = "1"
        token = resolve_token_source(self.token_provider)
        if token is not None:
            req_headers["Authorization"] = f"Bearer {token}"
        if extra:
            req_headers.update(extra)
        return req_headers

    def map_http_error(
        self,
        status: int,
        headers: Mapping[str, str] | Any,
        *,
        key: str = "",
        op: str = "",
    ) -> StorageError | InvalidPathError:
        """Translate HTTP error status to Kirin exception without reading error body."""
        loc = f" ({key!r})" if key else ""
        msg = f"Proxy HTTP {status} on {self.root_uri}{loc}"
        if status in (401, 403):
            return StorageAuthError(msg)
        if status == 413:
            return PayloadTooLargeError(msg)
        if status == 501:
            return StorageNotSupportedError(msg)
        if status == 400:
            err_header = headers.get("X-Kirin-Error") if headers is not None else None
            err_code = (err_header or "").strip().lower()
            if err_code == "invalid_path":
                return InvalidPathError(msg)
            return StorageError(msg)
        if status == 404:
            if op == "put_if_match":
                return PreconditionFailedError(msg)
            return ObjectNotFoundError(msg)
        if status in (409, 412):
            if op == "put_if_absent":
                return ObjectAlreadyExistsError(msg)
            if op == "put_if_match":
                return PreconditionFailedError(msg)
            return StorageError(msg)
        return StorageError(msg)

    def validate_redirect_target(self, location: str) -> Any:
        """Validate presigned redirect Location header (scheme, userinfo, host)."""
        if not location:
            raise StorageError("Proxy 3xx redirect missing Location header")
        parts = urlsplit(location)
        scheme = parts.scheme.lower()
        if scheme == "https":
            pass
        elif scheme == "http" and self.allow_http:
            pass
        else:
            raise StorageError(
                f"Disallowed presigned redirect scheme {scheme!r} on {self.root_uri}"
            )
        if not parts.hostname:
            raise StorageError("Presigned redirect Location missing hostname")
        if "@" in parts.netloc:
            raise StorageError("Presigned redirect Location cannot contain userinfo")
        if self.allowed_redirect_hosts is not None and not host_matches_allowlist(
            parts.hostname, self.allowed_redirect_hosts
        ):
            raise StorageError(
                f"Presigned redirect host {parts.hostname!r} is not in allowed_redirect_hosts"
            )
        return parts

    def open_get_response(
        self,
        key: str,
        *,
        range_header: str | None = None,
    ) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse, Mapping[str, str]]:
        """Issue GET /v1/objects/{key}, optionally following 1 header-stripped 307/302."""
        path = encode_object_path(self.base_parts.path, key)
        extra = {"Range": range_header} if range_header is not None else None
        headers = self.build_proxy_headers(extra)
        conn = open_http_connection(
            self.base_parts,
            timeout=self.timeout_seconds,
            ssl_context=self.ssl_context,
        )
        try:
            conn.request("GET", path, headers=headers)
            resp = conn.getresponse()
        except Exception as exc:
            conn.close()
            raise StorageError(
                f"Proxy GET failed on {self.root_uri} ({key!r}): "
                f"{type(exc).__name__}: {scrub_error_text(str(exc))}"
            ) from None

        if resp.status in (301, 302, 303, 307, 308):
            location = resp.getheader("Location") or ""
            saved_headers = {
                k: v
                for k in ("ETag", "X-Kirin-Version", "Last-Modified", "Content-Length")
                if (v := resp.getheader(k)) is not None
            }
            conn.close()
            if not self.allow_presigned_redirects or resp.status not in (302, 307):
                raise StorageError(
                    f"Proxy returned disallowed HTTP {resp.status} redirect on {self.root_uri}"
                )
            redir_parts = self.validate_redirect_target(location)
            redir_target = redir_parts.path or "/"
            if redir_parts.query:
                redir_target = f"{redir_target}?{redir_parts.query}"
            # Complete header stripping: ZERO proxy/caller headers forwarded!
            redir_headers: dict[str, str] = {}
            if range_header is not None:
                redir_headers["Range"] = range_header
            redir_conn = open_http_connection(
                redir_parts,
                timeout=self.timeout_seconds,
                ssl_context=self.ssl_context,
            )
            try:
                redir_conn.request("GET", redir_target, headers=redir_headers)
                redir_resp = redir_conn.getresponse()
            except Exception as exc:
                redir_conn.close()
                raise StorageError(
                    f"Presigned redirect GET failed for {key!r}: "
                    f"{type(exc).__name__}: {scrub_error_text(str(exc))}"
                ) from None
            if redir_resp.status in (301, 302, 303, 307, 308):
                redir_conn.close()
                raise StorageError("Presigned redirect exceeded maximum 1 hop")
            return redir_conn, redir_resp, saved_headers

        return conn, resp, {}

    def info_from_headers(
        self,
        key: str,
        resp: http.client.HTTPResponse,
        fallback_headers: Mapping[str, str] | None = None,
        *,
        size_override: int | None = None,
    ) -> ObjectInfo:
        """Build ObjectInfo from HTTP response headers with fallback from 307."""
        fb = fallback_headers or {}
        raw_etag = resp.getheader("ETag") or fb.get("ETag")
        raw_ver = resp.getheader("X-Kirin-Version") or fb.get("X-Kirin-Version")
        raw_lm = resp.getheader("Last-Modified") or fb.get("Last-Modified")
        raw_cl = resp.getheader("Content-Length") or fb.get("Content-Length")
        if size_override is not None:
            size = size_override
        elif raw_cl is not None:
            try:
                size = int(raw_cl)
            except ValueError:
                raise StorageError(
                    f"Invalid Content-Length header on {self.root_uri} ({key!r})"
                ) from None
            if size < 0:
                raise StorageError(
                    f"Negative Content-Length header on {self.root_uri} ({key!r})"
                )
        else:
            size = 0
        return ObjectInfo(
            path=key,
            size=size,
            last_modified=parse_http_timestamp(raw_lm),
            version=ObjectVersion(
                e_tag=normalize_received_etag(raw_etag),
                version=normalize_received_version(raw_ver),
            ),
        )

    def head(self, key: str) -> ObjectInfo:
        valid_key = validate_storage_key(key)
        path = encode_object_path(self.base_parts.path, valid_key)
        conn = open_http_connection(
            self.base_parts,
            timeout=self.timeout_seconds,
            ssl_context=self.ssl_context,
        )
        try:
            conn.request("HEAD", path, headers=self.build_proxy_headers())
            resp = conn.getresponse()
            if resp.status != 200:
                raise self.map_http_error(
                    resp.status, resp.headers, key=valid_key, op="head"
                )
            return self.info_from_headers(valid_key, resp)
        except (StorageError, InvalidPathError):
            raise
        except Exception as exc:
            raise StorageError(
                f"Proxy HEAD failed on {self.root_uri} ({valid_key!r}): "
                f"{type(exc).__name__}: {scrub_error_text(str(exc))}"
            ) from None
        finally:
            conn.close()

    def exists(self, key: str) -> bool:
        try:
            self.head(key)
            return True
        except ObjectNotFoundError:
            return False

    def get_bytes(
        self,
        key: str,
        *,
        max_bytes: int | None = None,
    ) -> GetResponse:
        valid_key = validate_storage_key(key)
        if max_bytes is not None and (type(max_bytes) is not int or max_bytes < 1):
            raise ValueError("max_bytes must be an int >= 1 or None")

        conn, resp, fallback = self.open_get_response(valid_key)
        try:
            if resp.status != 200:
                raise self.map_http_error(
                    resp.status, resp.headers, key=valid_key, op="get_bytes"
                )
            raw_cl = resp.getheader("Content-Length")
            if max_bytes is not None and raw_cl is not None:
                try:
                    if int(raw_cl) > max_bytes:
                        raise PayloadTooLargeError(
                            f"Object {valid_key!r} exceeds max_bytes ({max_bytes})"
                        )
                except ValueError:
                    pass

            chunks: list[bytes] = []
            total = 0
            while True:
                to_read = (
                    min(DISCARD_CHUNK_SIZE, max_bytes - total + 1)
                    if max_bytes is not None
                    else DISCARD_CHUNK_SIZE
                )
                chunk = resp.read(to_read)
                if not chunk:
                    break
                total += len(chunk)
                if max_bytes is not None and total > max_bytes:
                    raise PayloadTooLargeError(
                        f"Streamed object {valid_key!r} exceeded max_bytes ({max_bytes})"
                    )
                chunks.append(chunk)
            data = b"".join(chunks)
            # A body shorter than its declared Content-Length means the proxy or a
            # middlebox dropped the connection mid-response; never hand back
            # silently truncated bytes.
            if raw_cl is not None:
                try:
                    declared = int(raw_cl)
                except ValueError:
                    declared = None
                if declared is not None and declared != len(data):
                    raise StorageError(
                        f"Proxy returned {len(data)} bytes for {valid_key!r} but "
                        f"declared Content-Length {declared}"
                    )
            info = self.info_from_headers(
                valid_key, resp, fallback, size_override=len(data)
            )
            return GetResponse(data=data, info=info)
        except (StorageError, InvalidPathError):
            raise
        except Exception as exc:
            raise StorageError(
                f"Proxy get_bytes failed on {self.root_uri} ({valid_key!r}): "
                f"{type(exc).__name__}: {scrub_error_text(str(exc))}"
            ) from None
        finally:
            conn.close()

    @contextmanager
    def get_stream(
        self,
        key: str,
        *,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
    ) -> Iterator[Iterator[bytes]]:
        valid_key = validate_storage_key(key)
        validate_chunk_bound(chunk_size, name="chunk_size")
        conn, resp, _ = self.open_get_response(valid_key)
        try:
            if resp.status != 200:
                raise self.map_http_error(
                    resp.status, resp.headers, key=valid_key, op="get_stream"
                )
            raw_cl = resp.getheader("Content-Length")
            try:
                declared: int | None = int(raw_cl) if raw_cl is not None else None
            except ValueError:
                declared = None

            def chunk_iter() -> Iterator[bytes]:
                emitted = 0
                try:
                    while True:
                        chunk = resp.read(chunk_size)
                        if not chunk:
                            break
                        emitted += len(chunk)
                        yield chunk
                    # http.client returns b"" quietly on a short body; enforce the
                    # declared length so a mid-stream disconnect surfaces as an
                    # error instead of a silently truncated stream.
                    if declared is not None and emitted != declared:
                        raise StorageError(
                            f"Proxy stream for {valid_key!r} ended after {emitted} "
                            f"bytes; declared Content-Length {declared}"
                        )
                except Exception as exc:
                    raise StorageError(
                        f"Proxy get_stream failed on {self.root_uri} ({valid_key!r}): "
                        f"{type(exc).__name__}: {scrub_error_text(str(exc))}"
                    ) from None

            yield chunk_iter()
        finally:
            conn.close()

    def fetch_range(self, key: str, *, start: int, end: int) -> bytes:
        """Fetch byte range [start, end] (inclusive) safely with 200/206/416 handling.

        A short read (fewer bytes than the range before the connection ends)
        is a transport failure, not EOF: ``http.client`` returns ``b""`` quietly
        on a dropped connection, so without this guard a truncated range would
        look like a short file to ``ProxyStreamReader``.
        """
        expected_len = end - start + 1
        conn, resp, _ = self.open_get_response(key, range_header=f"bytes={start}-{end}")
        try:
            if resp.status == 206:
                cr = resp.getheader("Content-Range") or ""
                if cr.startswith("bytes "):
                    range_part = cr[6:].split("/", 1)[0]
                    if "-" in range_part:
                        cr_start = int(range_part.split("-", 1)[0])
                        if cr_start != start:
                            raise StorageError(
                                f"Proxy Content-Range start {cr_start} != {start}"
                            )
                out = bytearray()
                while len(out) < expected_len:
                    chunk = resp.read(min(DISCARD_CHUNK_SIZE, expected_len - len(out)))
                    if not chunk:
                        break
                    out.extend(chunk)
                if len(out) != expected_len:
                    raise StorageError(
                        f"Proxy range for {key!r} ended after {len(out)} of "
                        f"{expected_len} expected bytes"
                    )
                return bytes(out)

            if resp.status == 200:
                # Server ignored Range: stream-discard `start` bytes, read bounded window
                to_skip = start
                while to_skip > 0:
                    skipped = resp.read(min(DISCARD_CHUNK_SIZE, to_skip))
                    if not skipped:
                        raise StorageError(
                            f"Proxy body for {key!r} ended while seeking to byte {start}"
                        )
                    to_skip -= len(skipped)
                out = bytearray()
                while len(out) < expected_len:
                    chunk = resp.read(min(DISCARD_CHUNK_SIZE, expected_len - len(out)))
                    if not chunk:
                        break
                    out.extend(chunk)
                if len(out) != expected_len:
                    raise StorageError(
                        f"Proxy range for {key!r} ended after {len(out)} of "
                        f"{expected_len} expected bytes"
                    )
                return bytes(out)

            if resp.status == 416:
                raise StorageError(
                    f"Proxy Range unsatisfiable (HTTP 416) on {self.root_uri} ({key!r})"
                )
            raise self.map_http_error(
                resp.status, resp.headers, key=key, op="open_reader"
            )
        except (StorageError, InvalidPathError):
            raise
        except Exception as exc:
            raise StorageError(
                f"Proxy range read failed on {self.root_uri} ({key!r}): "
                f"{type(exc).__name__}: {scrub_error_text(str(exc))}"
            ) from None
        finally:
            conn.close()

    @contextmanager
    def open_reader(
        self,
        key: str,
        *,
        buffer_size: int = DEFAULT_BUFFER_SIZE,
        size: int | None = None,
    ) -> Iterator[BinaryIO]:
        valid_key = validate_storage_key(key)
        validate_chunk_bound(buffer_size, name="buffer_size")
        if size is not None and (type(size) is not int or size < 0):
            raise ValueError("size must be an int >= 0 or None")
        raw_reader = ProxyStreamReader(
            self, valid_key, buffer_size=buffer_size, size=size
        )
        buffered = io.BufferedReader(raw_reader, buffer_size=buffer_size)
        try:
            yield buffered  # type: ignore[misc]
        finally:
            buffered.close()

    def put_if_absent(
        self,
        key: str,
        data: bytes | Iterable[bytes],
        *,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
    ) -> ObjectVersion:
        valid_key = validate_storage_key(key)
        validate_chunk_bound(chunk_size, name="chunk_size")
        path = encode_object_path(self.base_parts.path, valid_key)
        conn = open_http_connection(
            self.base_parts,
            timeout=self.timeout_seconds,
            ssl_context=self.ssl_context,
        )
        iter_raised = False
        try:
            if isinstance(data, bytes):
                headers = self.build_proxy_headers(
                    {"If-None-Match": "*", "Content-Length": str(len(data))}
                )
                conn.request("PUT", path, body=data, headers=headers)
            else:
                headers = self.build_proxy_headers(
                    {"If-None-Match": "*", "Transfer-Encoding": "chunked"}
                )
                conn.putrequest("PUT", path)
                for hk, hv in headers.items():
                    conn.putheader(hk, hv)
                conn.endheaders()
                it = iter(data)
                while True:
                    try:
                        raw_chunk = next(it)
                    except StopIteration:
                        break
                    except BaseException:
                        iter_raised = True
                        conn.close()
                        raise
                    if not raw_chunk:
                        continue
                    bchunk = bytes(raw_chunk)
                    conn.send(f"{len(bchunk):x}\r\n".encode("ascii"))
                    conn.send(bchunk)
                    conn.send(b"\r\n")
                conn.send(b"0\r\n\r\n")

            resp = conn.getresponse()
            if resp.status not in (200, 201):
                raise self.map_http_error(
                    resp.status,
                    resp.headers,
                    key=valid_key,
                    op="put_if_absent",
                )
            return ObjectVersion(
                e_tag=normalize_received_etag(resp.getheader("ETag")),
                version=normalize_received_version(resp.getheader("X-Kirin-Version")),
            )
        except (StorageError, InvalidPathError):
            raise
        except Exception as exc:
            if iter_raised:
                raise
            raise StorageError(
                f"Proxy put_if_absent failed on {self.root_uri} ({valid_key!r}): "
                f"{type(exc).__name__}: {scrub_error_text(str(exc))}"
            ) from None
        finally:
            conn.close()

    def put_if_match(
        self,
        key: str,
        data: bytes,
        expected_version: ObjectVersion,
    ) -> ObjectVersion:
        valid_key = validate_storage_key(key)
        if not isinstance(data, bytes):
            raise TypeError(
                f"put_if_match data must be bytes, got {type(data).__name__}"
            )
        if expected_version.e_tag is None and expected_version.version is None:
            raise ValueError(
                "expected_version must contain at least one of e_tag or version"
            )

        extra: dict[str, str] = {"Content-Length": str(len(data))}
        if expected_version.e_tag is not None:
            clean_etag = validate_token_chars(
                expected_version.e_tag,
                label="expected_version.e_tag",
                forbid_quotes=True,
                error_cls=ValueError,
            )
            extra["If-Match"] = f'"{clean_etag}"'
        if expected_version.version is not None:
            clean_ver = validate_token_chars(
                expected_version.version,
                label="expected_version.version",
                forbid_quotes=False,
                error_cls=ValueError,
            )
            extra["X-Kirin-If-Version"] = clean_ver

        path = encode_object_path(self.base_parts.path, valid_key)
        conn = open_http_connection(
            self.base_parts,
            timeout=self.timeout_seconds,
            ssl_context=self.ssl_context,
        )
        try:
            conn.request(
                "PUT", path, body=data, headers=self.build_proxy_headers(extra)
            )
            resp = conn.getresponse()
            if resp.status not in (200, 201):
                raise self.map_http_error(
                    resp.status, resp.headers, key=valid_key, op="put_if_match"
                )
            return ObjectVersion(
                e_tag=normalize_received_etag(resp.getheader("ETag")),
                version=normalize_received_version(resp.getheader("X-Kirin-Version")),
            )
        except (StorageError, InvalidPathError):
            raise
        except Exception as exc:
            raise StorageError(
                f"Proxy put_if_match failed on {self.root_uri} ({valid_key!r}): "
                f"{type(exc).__name__}: {scrub_error_text(str(exc))}"
            ) from None
        finally:
            conn.close()

    def delete(self, key: str, *, missing_ok: bool = True) -> None:
        valid_key = validate_storage_key(key)
        path = encode_object_path(self.base_parts.path, valid_key)
        conn = open_http_connection(
            self.base_parts,
            timeout=self.timeout_seconds,
            ssl_context=self.ssl_context,
        )
        try:
            conn.request("DELETE", path, headers=self.build_proxy_headers())
            resp = conn.getresponse()
            if resp.status in (200, 204):
                return
            if resp.status == 404 and missing_ok:
                return
            raise self.map_http_error(
                resp.status, resp.headers, key=valid_key, op="delete"
            )
        except (StorageError, InvalidPathError):
            raise
        except Exception as exc:
            raise StorageError(
                f"Proxy delete failed on {self.root_uri} ({valid_key!r}): "
                f"{type(exc).__name__}: {scrub_error_text(str(exc))}"
            ) from None
        finally:
            conn.close()

    def read_bounded_json_response(
        self, resp: http.client.HTTPResponse, *, op: str
    ) -> dict[str, Any]:
        """Read <= LIST_PAGE_MAX_BYTES and parse strict JSON, translating errors to StorageError."""
        raw = resp.read(LIST_PAGE_MAX_BYTES + 1)
        if len(raw) > LIST_PAGE_MAX_BYTES:
            raise PayloadTooLargeError(
                f"Proxy {op} JSON response exceeded {LIST_PAGE_MAX_BYTES} bytes"
            )
        try:
            return parse_strict_json(raw)
        except (
            CorruptManifestError,
            UnsupportedFormatError,
            ValueError,
            UnicodeDecodeError,
        ) as exc:
            raise StorageError(
                f"Proxy {op} returned invalid JSON on {self.root_uri}: "
                f"{type(exc).__name__}"
            ) from None

    def delete_many(
        self,
        keys: Sequence[str],
        *,
        missing_ok: bool = True,
    ) -> None:
        if not keys:
            return
        validated = [validate_storage_key(k) for k in keys]
        prefix = self.base_parts.path.rstrip("/")
        path = f"{prefix}/v1/delete-many"

        for start in range(0, len(validated), DELETE_BATCH_SIZE):
            batch = validated[start : start + DELETE_BATCH_SIZE]
            body = json.dumps({"keys": batch}, separators=(",", ":")).encode("utf-8")
            conn = open_http_connection(
                self.base_parts,
                timeout=self.timeout_seconds,
                ssl_context=self.ssl_context,
            )
            try:
                conn.request(
                    "POST",
                    path,
                    body=body,
                    headers=self.build_proxy_headers(
                        {
                            "Content-Type": "application/json",
                            "Content-Length": str(len(body)),
                        }
                    ),
                )
                resp = conn.getresponse()
                if resp.status == 204:
                    continue
                if resp.status != 200:
                    raise self.map_http_error(
                        resp.status, resp.headers, op="delete_many"
                    )
                parsed = self.read_bounded_json_response(resp, op="delete_many")
                missing = parsed.get("missing", [])
                if not isinstance(missing, list):
                    raise StorageError("Proxy delete_many 'missing' field must be list")
                if not missing_ok and missing:
                    raise ObjectNotFoundError(
                        f"Object {missing[0]!r} not found during delete_many on {self.root_uri}"
                    )
            except (StorageError, InvalidPathError):
                raise
            except Exception as exc:
                raise StorageError(
                    f"Proxy delete_many failed on {self.root_uri}: "
                    f"{type(exc).__name__}: {scrub_error_text(str(exc))}"
                ) from None
            finally:
                conn.close()

    def parse_list_object(self, item: Any) -> ObjectInfo:
        """Convert one JSON list object entry into frozen ObjectInfo."""
        if not isinstance(item, Mapping):
            raise StorageError("Proxy list object entry must be an object")
        path = item.get("path")
        size = item.get("size")
        if type(path) is not str or type(size) is not int or size < 0:
            raise StorageError("Proxy list object missing valid path/size")
        return ObjectInfo(
            path=path,
            size=size,
            last_modified=parse_http_timestamp(item.get("last_modified")),
            version=ObjectVersion(
                e_tag=normalize_received_etag(item.get("e_tag")),
                version=normalize_received_version(item.get("version")),
            ),
        )

    def fetch_list_page(
        self,
        endpoint: str,
        *,
        norm_prefix: str | None,
        cursor: str | None,
    ) -> dict[str, Any]:
        """Fetch one bounded JSON pagination page."""
        params: dict[str, str] = {"prefix": norm_prefix or ""}
        if cursor is not None:
            params["cursor"] = cursor
        prefix = self.base_parts.path.rstrip("/")
        path = f"{prefix}{endpoint}?{urlencode(params)}"
        conn = open_http_connection(
            self.base_parts,
            timeout=self.timeout_seconds,
            ssl_context=self.ssl_context,
        )
        try:
            conn.request("GET", path, headers=self.build_proxy_headers())
            resp = conn.getresponse()
            if resp.status != 200:
                raise self.map_http_error(resp.status, resp.headers, op=endpoint)
            return self.read_bounded_json_response(resp, op=endpoint)
        except (StorageError, InvalidPathError):
            raise
        except Exception as exc:
            raise StorageError(
                f"Proxy {endpoint} failed on {self.root_uri}: "
                f"{type(exc).__name__}: {scrub_error_text(str(exc))}"
            ) from None
        finally:
            conn.close()

    def next_validated_cursor(
        self, page: Mapping[str, Any], seen_cursors: set[str]
    ) -> str | None:
        """Validate next_cursor length and cycle-freeness."""
        nxt = page.get("next_cursor")
        if nxt is None:
            return None
        if type(nxt) is not str or len(nxt.encode("utf-8")) > LIST_MAX_CURSOR_BYTES:
            raise StorageError("Proxy returned invalid or oversize next_cursor")
        if nxt in seen_cursors:
            raise StorageError("Proxy pagination cycle detected on next_cursor")
        seen_cursors.add(nxt)
        return nxt

    def list_prefix(self, prefix: str = "") -> Iterator[ObjectInfo]:
        norm_prefix = validate_storage_prefix(prefix)
        seen_cursors: set[str] = set()
        seen_paths: set[str] = set()
        cursor: str | None = None
        pages = 0
        yielded = 0

        while True:
            pages += 1
            if pages > LIST_MAX_PAGES:
                raise StorageError(
                    f"Proxy list_prefix exceeded LIST_MAX_PAGES ({LIST_MAX_PAGES})"
                )
            page = self.fetch_list_page(
                "/v1/list", norm_prefix=norm_prefix, cursor=cursor
            )
            raw_objects = page.get("objects")
            if not isinstance(raw_objects, list):
                raise StorageError("Proxy list response missing 'objects' list")
            for raw_item in raw_objects:
                info = self.parse_list_object(raw_item)
                if is_internal_hidden_path(info.path):
                    continue
                if not matches_segment_prefix(info.path, norm_prefix):
                    continue
                if info.path in seen_paths:
                    continue
                seen_paths.add(info.path)
                yielded += 1
                if yielded > LIST_MAX_ITEMS:
                    raise StorageError(
                        f"Proxy list_prefix exceeded LIST_MAX_ITEMS ({LIST_MAX_ITEMS})"
                    )
                yield info
            cursor = self.next_validated_cursor(page, seen_cursors)
            if cursor is None:
                break

    def list_with_delimiter(self, prefix: str = "") -> ListDelimiterResult:
        norm_prefix = validate_storage_prefix(prefix)
        seen_cursors: set[str] = set()
        cursor: str | None = None
        pages = 0
        prefixes_set: set[str] = set()
        objects_by_path: dict[str, ObjectInfo] = {}

        while True:
            pages += 1
            if pages > LIST_MAX_PAGES:
                raise StorageError(
                    f"Proxy list_with_delimiter exceeded LIST_MAX_PAGES ({LIST_MAX_PAGES})"
                )
            page = self.fetch_list_page(
                "/v1/list-delimiter", norm_prefix=norm_prefix, cursor=cursor
            )
            raw_prefixes = page.get("common_prefixes", [])
            raw_objects = page.get("objects", [])
            if not isinstance(raw_prefixes, list) or not isinstance(raw_objects, list):
                raise StorageError(
                    "Proxy list-delimiter response missing lists for common_prefixes/objects"
                )
            for raw_p in raw_prefixes:
                if type(raw_p) is not str:
                    raise StorageError("Proxy common_prefixes entry must be str")
                clean_p = raw_p.rstrip("/")
                if not clean_p or is_internal_hidden_path(clean_p):
                    continue
                if not matches_segment_prefix(clean_p, norm_prefix):
                    continue
                prefixes_set.add(clean_p)
            for raw_item in raw_objects:
                info = self.parse_list_object(raw_item)
                if is_internal_hidden_path(info.path):
                    continue
                if not matches_segment_prefix(info.path, norm_prefix):
                    continue
                objects_by_path[info.path] = info
            if len(prefixes_set) + len(objects_by_path) > LIST_MAX_ITEMS:
                raise StorageError(
                    f"Proxy list_with_delimiter exceeded LIST_MAX_ITEMS ({LIST_MAX_ITEMS})"
                )
            cursor = self.next_validated_cursor(page, seen_cursors)
            if cursor is None:
                break

        return ListDelimiterResult(
            common_prefixes=tuple(sorted(prefixes_set)),
            objects=tuple(objects_by_path[k] for k in sorted(objects_by_path)),
        )
