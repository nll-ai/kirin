"""Pure-stdlib HTTPS credential vending provider (Okta/WorkOS/Vault/STS brokers).

@spec AUTH-CRED-004, AUTH-CRED-005, AUTH-CRED-010, AUTH-CRED-011,
      AUTH-CRED-012, AUTH-CRED-013, AUTH-CRED-014, AUTH-SEC-001,
      AUTH-SEC-002, AUTH-SEC-003, AUTH-SEC-004, AUTH-SEC-011
"""

from __future__ import annotations

import json
import ssl
import urllib.error
import urllib.request
from collections.abc import Mapping
from typing import Any, Literal

from kirin.auth.types import (
    CREDENTIAL_REFRESH_MARGIN_SECONDS,
    HeadersSource,
    SingleFlightCredentialCache,
    TokenSource,
    VendorProviderKind,
    normalize_credential_payload,
    resolve_headers_source,
    resolve_token_source,
    validate_http_url,
    validate_positive_timeout,
    validate_provider_kind,
    validate_ssl_context,
)
from kirin.exceptions import (
    CorruptManifestError,
    PayloadTooLargeError,
    StorageAuthError,
    StorageConfigError,
    StorageError,
)
from kirin.storage.canonical_json import parse_strict_json
from kirin.storage.sanitize import scrub_error_text

CREDENTIAL_RESPONSE_MAX_BYTES: int = 65_536  # 64 KiB
DEFAULT_AUTH_TIMEOUT_SECONDS: float = 15.0


class RejectRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Redirect handler that rejects all 3xx redirects to prevent token leaks/SSRF."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        if fp is not None:
            try:
                fp.close()
            except Exception:
                pass
        raise StorageAuthError(
            f"Credential vendor returned disallowed HTTP {code} redirect"
        )


class HttpCredentialProvider:
    """Thread-safe pure-stdlib HTTPS client for short-lived cloud credential vending."""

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
    ) -> None:
        self.provider: VendorProviderKind = validate_provider_kind(provider)
        if method not in ("GET", "POST"):
            raise ValueError(f"method must be 'GET' or 'POST', got {method!r}")
        if method == "GET" and body is not None:
            raise StorageConfigError("HttpCredentialProvider cannot send body with GET")
        if type(allow_http) is not bool:
            raise ValueError("allow_http must be a bool")

        self.target_url, self.sanitized_url = validate_http_url(
            url, allow_http=allow_http, component="HttpCredentialProvider"
        )
        self.method = method
        self.timeout_seconds = validate_positive_timeout(timeout_seconds)
        self.ssl_context = validate_ssl_context(ssl_context)

        # Validate static token/headers upfront to fail fast on CRLF injection
        if isinstance(bearer_token, str):
            resolve_token_source(bearer_token)
        if isinstance(headers, Mapping):
            resolve_headers_source(headers)

        self.bearer_token = bearer_token
        self.extra_headers = headers
        if body is not None:
            if not isinstance(body, Mapping):
                raise StorageConfigError(
                    "body must be a JSON-serializable Mapping or None"
                )
            try:
                self.encoded_body: bytes | None = json.dumps(
                    dict(body), allow_nan=False, separators=(",", ":")
                ).encode("utf-8", errors="strict")
            except (TypeError, ValueError) as exc:
                raise StorageConfigError(
                    f"body is not valid JSON: {type(exc).__name__}"
                ) from None
        else:
            self.encoded_body = None

        self.cache = SingleFlightCredentialCache(
            refresh_margin_seconds=refresh_margin_seconds,
            cache_ttl_seconds=cache_ttl_seconds,
        )

    def invalidate(self) -> None:
        """Clear cached credential so the next invocation fetches anew."""
        self.cache.invalidate()

    def fetch_once(self) -> dict[str, Any]:
        """Execute one bounded HTTPS request against the credential vendor."""
        req_headers = resolve_headers_source(self.extra_headers)
        token = resolve_token_source(self.bearer_token)
        if token is not None:
            req_headers["Authorization"] = f"Bearer {token}"
        if self.encoded_body is not None:
            req_headers.setdefault("Content-Type", "application/json")
        req_headers.setdefault("Accept", "application/json")

        req = urllib.request.Request(
            self.target_url,
            data=self.encoded_body,
            headers=req_headers,
            method=self.method,
        )
        opener = urllib.request.build_opener(
            RejectRedirectHandler(),
            urllib.request.HTTPSHandler(context=self.ssl_context),
        )

        try:
            with opener.open(req, timeout=self.timeout_seconds) as resp:
                raw = resp.read(CREDENTIAL_RESPONSE_MAX_BYTES + 1)
        except StorageAuthError:
            raise
        except urllib.error.HTTPError as exc:
            status = exc.code
            exc.close()
            if status in (401, 403) or 300 <= status < 400:
                raise StorageAuthError(
                    f"Credential vendor {self.sanitized_url} rejected request (HTTP {status})"
                ) from None
            if status == 413:
                raise PayloadTooLargeError(
                    f"Credential vendor {self.sanitized_url} returned HTTP 413"
                ) from None
            raise StorageError(
                f"Credential vendor {self.sanitized_url} failed with HTTP {status}"
            ) from None
        except Exception as exc:
            raise StorageError(
                f"Credential vendor {self.sanitized_url} request failed: "
                f"{type(exc).__name__}: {scrub_error_text(str(exc))}"
            ) from None

        if len(raw) > CREDENTIAL_RESPONSE_MAX_BYTES:
            raise PayloadTooLargeError(
                f"Credential response exceeded {CREDENTIAL_RESPONSE_MAX_BYTES} bytes"
            )

        try:
            parsed = parse_strict_json(raw)
        except CorruptManifestError as exc:
            raise StorageAuthError(
                f"Malformed JSON from credential vendor {self.sanitized_url}: "
                f"{type(exc).__name__}"
            ) from None

        return normalize_credential_payload(parsed, provider=self.provider)

    def __call__(self) -> dict[str, Any]:
        """Return cached or freshly vended obstore-compatible credential dict."""
        return self.cache.get_or_fetch(self.fetch_once)

    def __repr__(self) -> str:
        return (
            f"HttpCredentialProvider(url={self.sanitized_url!r}, "
            f"provider={self.provider!r})"
        )
