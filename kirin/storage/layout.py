"""Format v1 storage key builders and path/name validators.

@spec STOR-FMT-001, STOR-FMT-002, STOR-FMT-003, STOR-FMT-004, STOR-FMT-005,
      STOR-FMT-006, STOR-FMT-007, STOR-FMT-008, STOR-FMT-009
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable

from kirin.exceptions import InvalidPathError

DATASET_NAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,127}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
PROBE_TOKEN_RE = re.compile(r"[0-9a-f]{32}")
PROBE_KEY_RE = re.compile(r"\.kirin-probe/[0-9a-f]{32}")

RESERVED_WINDOWS_DEVICES: frozenset[str] = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{i}" for i in range(10)}
    | {f"lpt{i}" for i in range(10)}
)

WINDOWS_ILLEGAL_CHARS: frozenset[str] = frozenset('<>:"|?*')
FORBIDDEN_UNICODE_CATEGORIES: frozenset[str] = frozenset({"Cc", "Cf", "Cs"})

MAX_LOGICAL_PATH_BYTES: int = 1024
MAX_SEGMENT_BYTES: int = 255


def require_strict_utf8_no_controls(value: str, *, label: str) -> str:
    """Verify value is a str encodable in strict UTF-8 with no Cc/Cf/Cs characters."""
    if type(value) is not str:
        raise TypeError(f"{label} must be a str, got {type(value).__name__}")
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise InvalidPathError(f"{label} contains invalid UTF-8 surrogates") from exc
    for ch in value:
        if unicodedata.category(ch) in FORBIDDEN_UNICODE_CATEGORIES:
            raise InvalidPathError(
                f"{label} contains forbidden control or format character U+{ord(ch):04X}"
            )
    return value


def is_windows_reserved_device(segment: str) -> bool:
    """Return True if segment's base stem before the first dot is a reserved device."""
    stem = segment.split(".", 1)[0].casefold()
    return stem in RESERVED_WINDOWS_DEVICES


def validate_sha256(digest: str) -> str:
    """Validate a strict 64-character lowercase hexadecimal SHA-256 digest."""
    if type(digest) is not str:
        raise TypeError(f"SHA-256 digest must be a str, got {type(digest).__name__}")
    if not SHA256_RE.fullmatch(digest):
        raise InvalidPathError(f"Invalid SHA-256 hex digest: {digest!r}")
    return digest


def validate_dataset_name(name: str) -> str:
    """Validate a Format v1 dataset name (lowercase ASCII, cross-platform safe)."""
    if type(name) is not str:
        raise TypeError(f"Dataset name must be a str, got {type(name).__name__}")
    if not DATASET_NAME_RE.fullmatch(name):
        raise InvalidPathError(f"Invalid dataset name: {name!r}")
    if name.endswith("."):
        raise InvalidPathError(f"Dataset name cannot end with '.': {name!r}")
    if is_windows_reserved_device(name):
        raise InvalidPathError(f"Dataset name is a reserved device name: {name!r}")
    return name


def validate_storage_key(key: str) -> str:
    """Validate a relative POSIX storage key inside a StorageBackend."""
    require_strict_utf8_no_controls(key, label="Storage key")
    if not key:
        raise InvalidPathError("Storage key cannot be empty")
    if key.startswith("/") or key.endswith("/") or "//" in key or "\\" in key:
        raise InvalidPathError(f"Invalid storage key syntax: {key!r}")

    segments = key.split("/")
    for seg in segments:
        if seg in ("", ".", ".."):
            raise InvalidPathError(f"Invalid storage key segment {seg!r} in {key!r}")

    first_norm = segments[0].rstrip(". ").casefold()
    if first_norm == ".kirin-locks":
        raise InvalidPathError(f"Reserved internal lock prefix in key: {key!r}")
    if first_norm == ".kirin-probe":
        if not PROBE_KEY_RE.fullmatch(key):
            raise InvalidPathError(f"Invalid probe storage key: {key!r}")
        return key

    if (
        len(segments) == 3
        and segments[0].rstrip(". ").casefold() == "datasets"
        and segments[2].rstrip(". ").casefold() == "head.json"
    ):
        if segments[0] != "datasets" or segments[2] != "head.json":
            raise InvalidPathError(f"Non-canonical head key alias: {key!r}")
        validate_dataset_name(segments[1])

    return key


def validate_storage_prefix(prefix: str) -> str | None:
    """Validate a listing prefix, returning None for root ('') listing."""
    if type(prefix) is not str:
        raise TypeError(f"Storage prefix must be a str, got {type(prefix).__name__}")
    if prefix == "":
        return None
    normalized = prefix[:-1] if prefix.endswith("/") else prefix
    validate_storage_key(normalized)
    first_norm = normalized.split("/", 1)[0].rstrip(". ").casefold()
    if first_norm in {".kirin-locks", ".kirin-probe"}:
        raise InvalidPathError(f"Reserved internal prefix cannot be listed: {prefix!r}")
    return normalized


def normalize_logical_path(path: str) -> str:
    """Normalize a commit logical path to cross-platform safe NFC POSIX form."""
    require_strict_utf8_no_controls(path, label="Logical path")
    if not path:
        raise InvalidPathError("Logical path cannot be empty")
    normalized = unicodedata.normalize("NFC", path)
    if len(normalized.encode("utf-8")) > MAX_LOGICAL_PATH_BYTES:
        raise InvalidPathError(
            f"Logical path exceeds {MAX_LOGICAL_PATH_BYTES} UTF-8 bytes"
        )
    if (
        "\\" in normalized
        or normalized.startswith("/")
        or normalized.endswith("/")
        or "//" in normalized
    ):
        raise InvalidPathError(f"Invalid logical path syntax: {path!r}")

    for seg in normalized.split("/"):
        if seg in ("", ".", ".."):
            raise InvalidPathError(f"Invalid logical path segment {seg!r} in {path!r}")
        if len(seg.encode("utf-8")) > MAX_SEGMENT_BYTES:
            raise InvalidPathError(
                f"Logical path segment exceeds {MAX_SEGMENT_BYTES} UTF-8 bytes"
            )
        if seg.endswith(".") or seg.endswith(" "):
            raise InvalidPathError(
                f"Logical path segment cannot end with '.' or space: {seg!r}"
            )
        if any(ch in WINDOWS_ILLEGAL_CHARS for ch in seg):
            raise InvalidPathError(
                f"Logical path segment contains Windows-illegal character: {seg!r}"
            )
        if is_windows_reserved_device(seg):
            raise InvalidPathError(
                f"Logical path segment is a reserved device name: {seg!r}"
            )

    return normalized


def check_manifest_path_invariants(paths: Iterable[str]) -> None:
    """Enforce case-folded NFC uniqueness and segment-prefix separation across paths."""
    seen_folded: dict[str, str] = {}
    segment_tuples: list[tuple[tuple[str, ...], str]] = []

    for p in paths:
        norm = normalize_logical_path(p)
        if norm != p:
            raise InvalidPathError(f"Manifest path is not normalized: {p!r}")
        folded = p.casefold()
        if folded in seen_folded:
            raise InvalidPathError(
                f"Case-folded path collision between {seen_folded[folded]!r} and {p!r}"
            )
        seen_folded[folded] = p
        segment_tuples.append((tuple(folded.split("/")), p))

    # Sort by segment tuple so any prefix precedes its descendants
    segment_tuples.sort(key=lambda item: item[0])
    for idx in range(len(segment_tuples) - 1):
        segs_a, path_a = segment_tuples[idx]
        segs_b, path_b = segment_tuples[idx + 1]
        if len(segs_a) < len(segs_b) and segs_b[: len(segs_a)] == segs_a:
            raise InvalidPathError(
                f"Path prefix collision between {path_a!r} and {path_b!r}"
            )


def blobs_prefix() -> str:
    """Return the top-level blobs storage prefix."""
    return "blobs"


def datasets_prefix() -> str:
    """Return the top-level datasets storage prefix."""
    return "datasets"


def blob_key(sha256_hex: str) -> str:
    """Return the Format v1 blob storage key for a validated SHA-256 hex digest."""
    digest = validate_sha256(sha256_hex)
    return f"blobs/{digest[:2]}/{digest[2:]}"


def dataset_prefix(name: str) -> str:
    """Return the storage prefix for a validated dataset name."""
    valid = validate_dataset_name(name)
    return f"datasets/{valid}"


def head_key(name: str) -> str:
    """Return the storage key for a dataset's mutable head.json."""
    valid = validate_dataset_name(name)
    return f"datasets/{valid}/head.json"


def commits_prefix(name: str) -> str:
    """Return the storage prefix for a dataset's immutable commit manifests."""
    valid = validate_dataset_name(name)
    return f"datasets/{valid}/commits"


def commit_key(name: str, commit_hash: str) -> str:
    """Return the storage key for a specific commit manifest."""
    valid_name = validate_dataset_name(name)
    valid_hash = validate_sha256(commit_hash)
    return f"datasets/{valid_name}/commits/{valid_hash}.json"


def probe_key(token: str) -> str:
    """Return an ephemeral probe storage key under .kirin-probe/."""
    if type(token) is not str or not PROBE_TOKEN_RE.fullmatch(token):
        raise InvalidPathError(f"Invalid probe token: {token!r}")
    return f".kirin-probe/{token}"


def is_mutable_head_key(key: str) -> bool:
    """Return True iff key matches exact datasets/<valid_dataset_name>/head.json."""
    if type(key) is not str:
        return False
    parts = key.split("/")
    if len(parts) != 3 or parts[0] != "datasets" or parts[2] != "head.json":
        return False
    try:
        validate_dataset_name(parts[1])
    except InvalidPathError:
        return False
    return True


def is_internal_hidden_path(path: str) -> bool:
    """Return True iff first segment after rstrip('. ').casefold() is internal."""
    first = path.split("/", 1)[0].rstrip(". ").casefold()
    return first in {".kirin-locks", ".kirin-probe"}


def matches_segment_prefix(path: str, prefix: str | None) -> bool:
    """Return True iff path lies under whole-segment boundary prefix."""
    if prefix is None:
        return True
    return path == prefix or path.startswith(prefix + "/")
