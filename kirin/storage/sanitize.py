"""URI canonicalization and error-text credential scrubbing.

@spec STOR-OPS-022, STOR-OPS-023, STOR-OPS-024
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit, urlunsplit

USERINFO_RE = re.compile(r"://[^/@\s]+@")
QUERY_RE = re.compile(r"\?[^ \t\r\n\"'<>]+")
AUTH_HEADER_RE = re.compile(r"(?i)(authorization\s*:\s*)[^\r\n,;]+")
BEARER_RE = re.compile(r"(?i)\bbearer\s+\S+")
AWS_AKIA_RE = re.compile(r"\bAKIA[0-9A-Z]{16}\b")
SECRET_PARAM_RE = re.compile(
    r"(?i)\b(sig|signature|x-amz-signature|x-amz-security-token|"
    r"x-goog-signature|x-goog-credential|access_token|api_key|"
    r"secretaccesskey|secret_access_key|password|token)=[^&\s\"'<>]+"
)


def sanitize_uri(uri: str) -> str:
    """Strip userinfo, query, fragment, and trailing slash (preserving file:/// & memory://)."""
    parts = urlsplit(uri)
    scheme = parts.scheme.lower()
    netloc = parts.netloc
    if "@" in netloc:
        netloc = netloc.rsplit("@", 1)[1]
    path = parts.path
    if scheme == "file":
        if path != "/":
            path = path.rstrip("/")
        return urlunsplit((scheme, netloc, path, "", ""))
    if scheme == "memory":
        path = path.rstrip("/")
        if not netloc and not path:
            return "memory://"
        return urlunsplit((scheme, netloc, path, "", ""))
    path = path.rstrip("/")
    return urlunsplit((scheme, netloc, path, "", ""))


def scrub_error_text(text: str) -> str:
    """Redact credentials, signed query strings, and auth tokens from error text."""
    redacted = USERINFO_RE.sub("://<redacted>@", text)
    redacted = QUERY_RE.sub("?<redacted>", redacted)
    redacted = AUTH_HEADER_RE.sub(r"\1<redacted>", redacted)
    redacted = BEARER_RE.sub("Bearer <redacted>", redacted)
    redacted = AWS_AKIA_RE.sub("<redacted-key>", redacted)
    redacted = SECRET_PARAM_RE.sub(r"\1=<redacted>", redacted)
    return redacted
