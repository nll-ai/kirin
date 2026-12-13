"""Shared auth types, expiry parser, SSL validation, and single-flight cache.

@spec AUTH-CRED-001, AUTH-CRED-002, AUTH-CRED-003, AUTH-CRED-004,
      AUTH-CRED-011, AUTH-SEC-001, AUTH-SEC-003, AUTH-SEC-004
"""

from __future__ import annotations

import math
import re
import ssl
import threading
import time
import unicodedata
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, TypeAlias
from urllib.parse import urlsplit

from loguru import logger

from kirin.exceptions import StorageAuthError, StorageConfigError
from kirin.storage.canonical_json import utc_now
from kirin.storage.layout import FORBIDDEN_UNICODE_CATEGORIES
from kirin.storage.sanitize import sanitize_uri

HTTP_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")

VendorProviderKind: TypeAlias = Literal["s3", "gcs", "azure"]
ConditionalPutMode: TypeAlias = Literal["etag", "none"]
TokenSource: TypeAlias = str | Callable[[], str]
HeadersSource: TypeAlias = Mapping[str, str] | Callable[[], Mapping[str, str]]
CredentialCallable: TypeAlias = Callable[[], dict[str, Any]]

CREDENTIAL_REFRESH_MARGIN_SECONDS: float = 60.0


def validate_provider_kind(provider: Any) -> VendorProviderKind:
    """Validate provider is one of 's3', 'gcs', or 'azure'."""
    if provider not in ("s3", "gcs", "azure"):
        raise ValueError(f"provider must be 's3', 'gcs', or 'azure'; got {provider!r}")
    return provider


def validate_positive_timeout(value: Any, *, name: str = "timeout_seconds") -> float:
    """Validate a finite positive float/int timeout (rejecting bool)."""
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a finite number > 0, got {value!r}")
    return float(value)


def validate_ssl_context(ctx: ssl.SSLContext | None) -> ssl.SSLContext:
    """Validate an SSLContext enforces CERT_REQUIRED and check_hostname."""
    if ctx is None:
        return ssl.create_default_context()
    if not isinstance(ctx, ssl.SSLContext):
        raise StorageConfigError(
            f"ssl_context must be ssl.SSLContext or None, got {type(ctx).__name__}"
        )
    if ctx.verify_mode != ssl.CERT_REQUIRED or not ctx.check_hostname:
        raise StorageConfigError(
            "ssl_context must enforce CERT_REQUIRED and check_hostname=True"
        )
    return ctx


def validate_http_header_value(name: str, value: str) -> tuple[str, str]:
    """Reject CR, LF, NUL, control, and bidi/format characters in HTTP headers."""
    if type(name) is not str or not name:
        raise ValueError("HTTP header name must be a non-empty str")
    if type(value) is not str:
        raise ValueError(f"HTTP header value for {name!r} must be a str")
    if not HTTP_HEADER_NAME_RE.fullmatch(name):
        raise ValueError(f"HTTP header name {name!r} contains invalid token characters")
    for part, label in ((name, "header name"), (value, f"header value ({name!r})")):
        for ch in part:
            code = ord(ch)
            if code < 32 or code == 127:
                raise ValueError(
                    f"HTTP {label} contains forbidden control character U+{code:04X}"
                )
            if unicodedata.category(ch) in FORBIDDEN_UNICODE_CATEGORIES:
                raise ValueError(
                    f"HTTP {label} contains forbidden format/control character "
                    f"U+{code:04X}"
                )
    return name, value


def validate_http_url(
    url: str,
    *,
    allow_http: bool,
    component: str,
) -> tuple[str, str]:
    """Validate HTTPS (or opt-in HTTP) URL with zero userinfo, query, or fragment.

    Returns ``(normalized_url, sanitized_url)``.
    """
    if type(url) is not str or not url:
        raise StorageConfigError(f"{component} URL must be a non-empty str")
    try:
        parts = urlsplit(url)
        _ = parts.port
    except ValueError as exc:
        raise StorageConfigError(
            f"{component} URL is malformed: {type(exc).__name__}"
        ) from None
    scheme = parts.scheme.lower()
    if scheme not in ("https", "http"):
        raise StorageConfigError(
            f"{component} URL must use https:// (or http:// with allow_http=True), "
            f"got scheme {scheme!r}"
        )
    if not parts.hostname:
        raise StorageConfigError(f"{component} URL is missing hostname")
    if "@" in parts.netloc:
        raise StorageConfigError(f"{component} URL must not contain embedded userinfo")
    if parts.query or parts.fragment:
        raise StorageConfigError(
            f"{component} URL must not contain query strings or fragments"
        )
    sanitized = sanitize_uri(url)
    if scheme == "http":
        if not allow_http:
            raise StorageConfigError(
                f"Cleartext http:// rejected on {component}; pass allow_http=True "
                "explicitly for local testing"
            )
        logger.warning(
            "Insecure allow_http=True enabled on {} for {}", component, sanitized
        )
    return url, sanitized


def parse_credential_expiry(raw: Any) -> datetime | None:
    """Parse future ISO-8601 UTC/offset credential expiry (rejects naive/expired)."""
    if raw is None:
        return None
    if type(raw) is not str or not raw:
        raise StorageAuthError(
            f"Credential expiry must be an ISO-8601 string or None, got {type(raw).__name__}"
        )
    if ":60" in raw or "T24:" in raw:
        raise StorageAuthError("Credential expiry contains invalid leap second")
    iso_str = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        parsed = datetime.fromisoformat(iso_str)
    except ValueError as exc:
        raise StorageAuthError(
            f"Invalid ISO-8601 credential expiry: {type(exc).__name__}"
        ) from None
    if parsed.tzinfo is None:
        raise StorageAuthError(
            "Credential expiry must include a timezone offset or 'Z'"
        )
    utc_dt = parsed.astimezone(timezone.utc)
    if utc_dt <= utc_now():
        raise StorageAuthError("Vended credential is already expired")
    return utc_dt


def normalize_credential_payload(
    payload: Mapping[str, Any], *, provider: VendorProviderKind
) -> dict[str, Any]:
    """Validate and normalize parsed vendor/command JSON into obstore credential dict."""
    if not isinstance(payload, Mapping):
        raise StorageAuthError("Credential payload must be a JSON object")
    if provider == "s3":
        access_key = payload.get("access_key_id") or payload.get("AccessKeyId")
        secret_key = payload.get("secret_access_key") or payload.get("SecretAccessKey")
        token = (
            payload.get("token")
            if "token" in payload
            else payload.get("session_token", payload.get("SessionToken"))
        )
        raw_exp = (
            payload.get("expires_at")
            if "expires_at" in payload
            else payload.get("Expiration")
        )
        if type(access_key) is not str or not access_key:
            raise StorageAuthError("S3 credential payload missing access_key_id")
        if type(secret_key) is not str or not secret_key:
            raise StorageAuthError("S3 credential payload missing secret_access_key")
        if token is not None and type(token) is not str:
            raise StorageAuthError("S3 credential token must be str or None")
        expires_at = parse_credential_expiry(raw_exp)
        return {
            "access_key_id": access_key,
            "secret_access_key": secret_key,
            "token": token,
            "expires_at": expires_at,
        }

    if provider == "gcs":
        token = payload.get("token") or payload.get("access_token")
        if type(token) is not str or not token:
            raise StorageAuthError("GCS credential payload missing token")
        expires_at = parse_credential_expiry(payload.get("expires_at"))
        return {"token": token, "expires_at": expires_at}

    # Azure: exactly one of token/access_token, sas_token, or access_key
    bearer = payload.get("token") or payload.get("access_token")
    sas = payload.get("sas_token")
    key = payload.get("access_key")
    present = [
        (name, val)
        for name, val in (("token", bearer), ("sas_token", sas), ("access_key", key))
        if val is not None
    ]
    if len(present) != 1:
        raise StorageAuthError(
            "Azure credential payload must contain exactly one of "
            "'token', 'sas_token', or 'access_key'"
        )
    field_name, field_val = present[0]
    if type(field_val) is not str or not field_val:
        raise StorageAuthError(
            f"Azure credential {field_name!r} must be a non-empty str"
        )
    expires_at = parse_credential_expiry(payload.get("expires_at"))
    return {field_name: field_val, "expires_at": expires_at}


def resolve_token_source(source: TokenSource | None) -> str | None:
    """Evaluate a static or callable bearer token and validate against CRLF injection."""
    if source is None:
        return None
    token = source() if callable(source) else source
    if type(token) is not str or not token:
        raise ValueError("Bearer token must be a non-empty str")
    validate_http_header_value("Authorization", f"Bearer {token}")
    return token


def resolve_headers_source(source: HeadersSource | None) -> dict[str, str]:
    """Evaluate static or callable headers mapping and validate all entries."""
    if source is None:
        return {}
    raw = source() if callable(source) else source
    if not isinstance(raw, Mapping):
        raise TypeError(
            f"headers must be a Mapping or callable returning Mapping, got {type(raw).__name__}"
        )
    out: dict[str, str] = {}
    for k, v in raw.items():
        vk, vv = validate_http_header_value(k, v)
        out[vk] = vv
    return out


class SingleFlightCredentialCache:
    """Thread-safe single-flight credential cache with expiry margin and optional TTL."""

    def __init__(
        self,
        *,
        refresh_margin_seconds: float = CREDENTIAL_REFRESH_MARGIN_SECONDS,
        cache_ttl_seconds: float | None = None,
    ) -> None:
        if (
            type(refresh_margin_seconds) not in (int, float)
            or not math.isfinite(refresh_margin_seconds)
            or refresh_margin_seconds < 0
        ):
            raise ValueError("refresh_margin_seconds must be a finite number >= 0")
        if cache_ttl_seconds is not None:
            validate_positive_timeout(cache_ttl_seconds, name="cache_ttl_seconds")
        self.margin = timedelta(seconds=float(refresh_margin_seconds))
        self.cache_ttl = (
            float(cache_ttl_seconds) if cache_ttl_seconds is not None else None
        )
        self.lock = threading.Lock()
        self.cached_cred: dict[str, Any] | None = None
        self.cached_monotonic: float = 0.0

    def is_fresh(self) -> bool:
        """Return True iff cached_cred is still valid under expiry margin / TTL."""
        if self.cached_cred is None:
            return False
        exp = self.cached_cred.get("expires_at")
        if exp is not None:
            return utc_now() + self.margin < exp
        if self.cache_ttl is not None:
            return (time.monotonic() - self.cached_monotonic) < self.cache_ttl
        return True

    def get_or_fetch(self, fetch_fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        """Return cached credential or serialize one refresh under lock."""
        with self.lock:
            if self.is_fresh():
                assert self.cached_cred is not None
                return dict(self.cached_cred)
            fresh = fetch_fn()
            self.cached_cred = dict(fresh)
            self.cached_monotonic = time.monotonic()
            return dict(fresh)

    def invalidate(self) -> None:
        """Clear cached credential so the next call fetches fresh credentials."""
        with self.lock:
            self.cached_cred = None
            self.cached_monotonic = 0.0
