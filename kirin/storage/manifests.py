"""Format v1 typed manifest dataclasses, validators, parsers, and serializers.

@spec STOR-FMT-011, STOR-FMT-012, STOR-FMT-020, STOR-FMT-021, STOR-FMT-022,
      STOR-FMT-023, STOR-FMT-024, STOR-FMT-025
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import Any

from kirin.exceptions import (
    CorruptManifestError,
    IntegrityError,
    InvalidPathError,
    PayloadTooLargeError,
    UnsupportedFormatError,
)
from kirin.storage.canonical_json import (
    DEFAULT_MAX_JSON_DEPTH,
    compute_commit_hash,
    dumps_jcs,
    format_utc_timestamp,
    freeze_json_value,
    parse_strict_json,
    parse_utc_timestamp,
)
from kirin.storage.layout import (
    FORBIDDEN_UNICODE_CATEGORIES,
    check_manifest_path_invariants,
    validate_dataset_name,
    validate_sha256,
)

FORMAT_VERSION: int = 1
HEAD_MAX_BYTES: int = 65_536  # 64 KiB
COMMIT_MAX_BYTES: int = 67_108_864  # 64 MiB default
MESSAGE_MAX_BYTES: int = 65_536  # 64 KiB
CONTENT_TYPE_MAX_LEN: int = 255

HEAD_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "format_version",
        "dataset_name",
        "description",
        "head",
        "commit_count",
        "updated_at",
    }
)
COMMIT_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "format_version",
        "dataset_name",
        "hash",
        "parent_hash",
        "message",
        "timestamp",
        "tags",
        "metadata",
        "files",
    }
)
FILE_ENTRY_ALLOWED_KEYS: frozenset[str] = frozenset(
    {"hash", "size", "content_type", "metadata"}
)

MIME_TYPE_SUBTYPE_RE = re.compile(
    r"^[A-Za-z0-9!#$%&'*+.^_`|~-]+/[A-Za-z0-9!#$%&'*+.^_`|~-]+$"
)


def validate_text_field(
    value: Any,
    *,
    label: str,
    allow_newline_tab: bool,
    max_bytes: int | None,
    error_cls: type[Exception],
) -> str:
    """Validate strict UTF-8 text free of forbidden Unicode Cc/Cf/Cs characters."""
    if type(value) is not str:
        raise error_cls(f"{label} must be a str, got {type(value).__name__}")
    try:
        encoded = value.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise error_cls(f"{label} contains invalid UTF-8") from exc
    if max_bytes is not None and len(encoded) > max_bytes:
        raise error_cls(f"{label} exceeds maximum {max_bytes} UTF-8 bytes")
    for ch in value:
        if allow_newline_tab and ch in ("\n", "\t"):
            continue
        if unicodedata.category(ch) in FORBIDDEN_UNICODE_CATEGORIES:
            raise error_cls(
                f"{label} contains forbidden control/format character U+{ord(ch):04X}"
            )
    return value


def validate_description(
    description: Any, *, error_cls: type[Exception] = ValueError
) -> str:
    """Validate a dataset description string."""
    return validate_text_field(
        description,
        label="description",
        allow_newline_tab=True,
        max_bytes=None,
        error_cls=error_cls,
    )


def validate_message(message: Any, *, error_cls: type[Exception] = ValueError) -> str:
    """Validate a commit message string."""
    text = validate_text_field(
        message,
        label="message",
        allow_newline_tab=True,
        max_bytes=MESSAGE_MAX_BYTES,
        error_cls=error_cls,
    )
    if text.strip() == "":
        raise error_cls("Commit message cannot be empty or whitespace-only")
    return text


def validate_tag(tag: Any, *, error_cls: type[Exception] = ValueError) -> str:
    """Validate a single non-empty control-free commit tag."""
    text = validate_text_field(
        tag,
        label="tag",
        allow_newline_tab=False,
        max_bytes=None,
        error_cls=error_cls,
    )
    if text == "":
        raise error_cls("Commit tags cannot be empty")
    return text


def validate_content_type(
    content_type: Any, *, error_cls: type[Exception] = ValueError
) -> str | None:
    """Validate an optional MIME content_type string."""
    if content_type is None:
        return None
    if type(content_type) is not str:
        raise error_cls(
            f"content_type must be str or None, got {type(content_type).__name__}"
        )
    if len(content_type) > CONTENT_TYPE_MAX_LEN or not content_type.isascii():
        raise error_cls(
            f"content_type must be ASCII and <= {CONTENT_TYPE_MAX_LEN} chars"
        )
    for ch in content_type:
        if unicodedata.category(ch) in FORBIDDEN_UNICODE_CATEGORIES:
            raise error_cls("content_type contains forbidden control character")
    main_type = content_type.split(";", 1)[0].strip()
    if not MIME_TYPE_SUBTYPE_RE.fullmatch(main_type):
        raise error_cls(f"Invalid MIME content_type syntax: {content_type!r}")
    return content_type


def check_format_version(raw_obj: Mapping[str, Any]) -> int:
    """Validate format_version == 1 using exact type(v) is int dispatch."""
    if "format_version" not in raw_obj:
        raise CorruptManifestError("Manifest missing required 'format_version'")
    ver = raw_obj["format_version"]
    if type(ver) is not int:
        raise CorruptManifestError(
            f"Manifest format_version must be an exact int, got {type(ver).__name__}"
        )
    if ver != FORMAT_VERSION:
        raise UnsupportedFormatError(
            f"Unsupported manifest format_version: {ver} (expected {FORMAT_VERSION})"
        )
    return ver


@dataclass(frozen=True)
class FileEntry:
    """Immutable metadata describing one versioned file inside a commit manifest."""

    hash: str
    size: int
    content_type: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))


@dataclass(frozen=True)
class HeadManifest:
    """Immutable representation of datasets/<name>/head.json."""

    format_version: int
    dataset_name: str
    description: str
    head: str | None
    commit_count: int
    updated_at: datetime


@dataclass(frozen=True)
class CommitManifest:
    """Immutable representation of datasets/<name>/commits/<hash>.json."""

    format_version: int
    dataset_name: str
    hash: str
    parent_hash: str | None
    message: str
    timestamp: datetime
    tags: tuple[str, ...]
    metadata: Mapping[str, Any]
    files: Mapping[str, FileEntry]


def file_entry_to_payload(entry: FileEntry) -> dict[str, Any]:
    """Convert a FileEntry into a JSON-ready canonical dictionary."""
    return {
        "hash": entry.hash,
        "size": entry.size,
        "content_type": entry.content_type,
        "metadata": entry.metadata,
    }


def commit_manifest_to_payload(
    manifest: CommitManifest, *, include_hash: bool = True
) -> dict[str, Any]:
    """Convert a CommitManifest into a JSON-ready dictionary."""
    payload: dict[str, Any] = {
        "format_version": manifest.format_version,
        "dataset_name": manifest.dataset_name,
        "parent_hash": manifest.parent_hash,
        "message": manifest.message,
        "timestamp": format_utc_timestamp(manifest.timestamp),
        "tags": list(manifest.tags),
        "metadata": manifest.metadata,
        "files": {
            path: file_entry_to_payload(entry) for path, entry in manifest.files.items()
        },
    }
    if include_hash:
        payload["hash"] = manifest.hash
    return payload


def parse_head_manifest(raw: bytes, *, dataset_name: str) -> HeadManifest:
    """Parse and validate datasets/<name>/head.json bytes."""
    expected_name = validate_dataset_name(dataset_name)
    obj = parse_strict_json(raw, max_depth=DEFAULT_MAX_JSON_DEPTH)
    check_format_version(obj)

    extra = set(obj.keys()) - HEAD_ALLOWED_KEYS
    if extra:
        raise CorruptManifestError(f"Unknown keys in head.json: {sorted(extra)!r}")
    missing = HEAD_ALLOWED_KEYS - set(obj.keys())
    if missing:
        raise CorruptManifestError(
            f"Missing required keys in head.json: {sorted(missing)!r}"
        )

    raw_name = obj["dataset_name"]
    if type(raw_name) is not str:
        raise CorruptManifestError("head.json dataset_name must be a str")
    try:
        valid_name = validate_dataset_name(raw_name)
    except (TypeError, InvalidPathError) as exc:
        raise CorruptManifestError(f"Invalid dataset_name in head.json: {exc}") from exc
    if valid_name != expected_name:
        raise CorruptManifestError(
            f"head.json dataset_name {valid_name!r} does not match {expected_name!r}"
        )

    description = validate_description(
        obj["description"], error_cls=CorruptManifestError
    )

    head_val = obj["head"]
    if head_val is not None:
        if type(head_val) is not str:
            raise CorruptManifestError("head.json head must be str or null")
        try:
            validate_sha256(head_val)
        except InvalidPathError as exc:
            raise CorruptManifestError(
                f"Invalid head hash in head.json: {exc}"
            ) from exc

    commit_count = obj["commit_count"]
    if type(commit_count) is not int or commit_count < 0:
        raise CorruptManifestError("head.json commit_count must be an int >= 0")
    if (head_val is None) != (commit_count == 0):
        raise CorruptManifestError(
            "head.json invariant violated: head is null iff commit_count == 0"
        )

    updated_at = parse_utc_timestamp(obj["updated_at"])

    return HeadManifest(
        format_version=FORMAT_VERSION,
        dataset_name=valid_name,
        description=description,
        head=head_val,
        commit_count=commit_count,
        updated_at=updated_at,
    )


def serialize_head_manifest(manifest: HeadManifest) -> bytes:
    """Validate and encode a HeadManifest to UTF-8 JSON bytes (<= HEAD_MAX_BYTES)."""
    if (
        type(manifest.format_version) is not int
        or manifest.format_version != FORMAT_VERSION
    ):
        raise ValueError(f"HeadManifest format_version must be {FORMAT_VERSION}")
    valid_name = validate_dataset_name(manifest.dataset_name)
    description = validate_description(manifest.description, error_cls=ValueError)
    if manifest.head is not None:
        validate_sha256(manifest.head)
    if type(manifest.commit_count) is not int or manifest.commit_count < 0:
        raise ValueError("HeadManifest commit_count must be an int >= 0")
    if (manifest.head is None) != (manifest.commit_count == 0):
        raise ValueError(
            "HeadManifest invariant violated: head is None iff commit_count == 0"
        )

    payload = {
        "format_version": FORMAT_VERSION,
        "dataset_name": valid_name,
        "description": description,
        "head": manifest.head,
        "commit_count": manifest.commit_count,
        "updated_at": format_utc_timestamp(manifest.updated_at),
    }
    encoded = json.dumps(
        payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode("utf-8", errors="strict")
    if len(encoded) > HEAD_MAX_BYTES:
        raise PayloadTooLargeError(
            f"Serialized head.json ({len(encoded)} bytes) exceeds HEAD_MAX_BYTES ({HEAD_MAX_BYTES})"
        )
    return encoded


def parse_commit_manifest(
    raw: bytes,
    *,
    dataset_name: str,
    expected_hash: str,
) -> CommitManifest:
    """Parse, validate, and verify a Format v1 commit manifest."""
    expected_name = validate_dataset_name(dataset_name)
    expected_digest = validate_sha256(expected_hash)

    obj = parse_strict_json(raw, max_depth=DEFAULT_MAX_JSON_DEPTH)
    check_format_version(obj)

    extra = set(obj.keys()) - COMMIT_ALLOWED_KEYS
    if extra:
        raise CorruptManifestError(
            f"Unknown keys in commit manifest: {sorted(extra)!r}"
        )
    missing = COMMIT_ALLOWED_KEYS - set(obj.keys())
    if missing:
        raise CorruptManifestError(
            f"Missing required keys in commit manifest: {sorted(missing)!r}"
        )

    raw_name = obj["dataset_name"]
    if type(raw_name) is not str:
        raise CorruptManifestError("commit dataset_name must be a str")
    try:
        valid_name = validate_dataset_name(raw_name)
    except (TypeError, InvalidPathError) as exc:
        raise CorruptManifestError(f"Invalid dataset_name in commit: {exc}") from exc
    if valid_name != expected_name:
        raise CorruptManifestError(
            f"Commit dataset_name {valid_name!r} does not match {expected_name!r}"
        )

    raw_hash = obj["hash"]
    if type(raw_hash) is not str:
        raise CorruptManifestError("commit hash must be a str")
    try:
        commit_hash = validate_sha256(raw_hash)
    except InvalidPathError as exc:
        raise CorruptManifestError(f"Invalid hash in commit: {exc}") from exc

    parent_hash = obj["parent_hash"]
    if parent_hash is not None:
        if type(parent_hash) is not str:
            raise CorruptManifestError("commit parent_hash must be str or null")
        try:
            validate_sha256(parent_hash)
        except InvalidPathError as exc:
            raise CorruptManifestError(f"Invalid parent_hash in commit: {exc}") from exc
        if parent_hash == commit_hash:
            raise CorruptManifestError("Commit parent_hash cannot equal hash")

    message = validate_message(obj["message"], error_cls=CorruptManifestError)
    timestamp = parse_utc_timestamp(obj["timestamp"])

    raw_tags = obj["tags"]
    if type(raw_tags) is not list:
        raise CorruptManifestError("commit tags must be a list")
    seen_tags: set[str] = set()
    tags_list: list[str] = []
    for raw_tag in raw_tags:
        tag = validate_tag(raw_tag, error_cls=CorruptManifestError)
        if tag in seen_tags:
            raise CorruptManifestError(f"Duplicate tag in commit manifest: {tag!r}")
        seen_tags.add(tag)
        tags_list.append(tag)

    raw_meta = obj["metadata"]
    if type(raw_meta) is not dict:
        raise CorruptManifestError("commit metadata must be a JSON object")

    raw_files = obj["files"]
    if type(raw_files) is not dict:
        raise CorruptManifestError("commit files must be a JSON object")

    try:
        check_manifest_path_invariants(raw_files.keys())
    except (TypeError, InvalidPathError) as exc:
        raise CorruptManifestError(f"Invalid file paths in commit: {exc}") from exc

    parsed_files: dict[str, FileEntry] = {}
    for logical_path, raw_entry in sorted(raw_files.items()):
        if type(raw_entry) is not dict:
            raise CorruptManifestError(
                f"FileEntry for {logical_path!r} must be a JSON object"
            )
        extra_e = set(raw_entry.keys()) - FILE_ENTRY_ALLOWED_KEYS
        if extra_e:
            raise CorruptManifestError(
                f"Unknown keys in FileEntry {logical_path!r}: {sorted(extra_e)!r}"
            )
        for req_key in ("hash", "size"):
            if req_key not in raw_entry:
                raise CorruptManifestError(
                    f"FileEntry {logical_path!r} missing required key {req_key!r}"
                )
        entry_hash = raw_entry["hash"]
        if type(entry_hash) is not str:
            raise CorruptManifestError(f"FileEntry {logical_path!r} hash must be str")
        try:
            validate_sha256(entry_hash)
        except InvalidPathError as exc:
            raise CorruptManifestError(
                f"FileEntry {logical_path!r} has invalid hash: {exc}"
            ) from exc

        entry_size = raw_entry["size"]
        if type(entry_size) is not int or entry_size < 0:
            raise CorruptManifestError(
                f"FileEntry {logical_path!r} size must be int >= 0"
            )

        entry_ct = validate_content_type(
            raw_entry.get("content_type"), error_cls=CorruptManifestError
        )
        entry_meta = raw_entry.get("metadata", {})
        if type(entry_meta) is not dict:
            raise CorruptManifestError(
                f"FileEntry {logical_path!r} metadata must be a JSON object"
            )

        parsed_files[logical_path] = FileEntry(
            hash=entry_hash,
            size=entry_size,
            content_type=entry_ct,
            metadata=freeze_json_value(entry_meta),
        )

    # Mandatory integrity verification
    if commit_hash != expected_digest:
        raise IntegrityError(
            f"Commit hash {commit_hash!r} does not match expected {expected_digest!r}"
        )

    payload_without_hash = {k: v for k, v in obj.items() if k != "hash"}
    try:
        recomputed = compute_commit_hash(payload_without_hash)
    except ValueError as exc:
        raise CorruptManifestError(
            f"Commit failed JCS canonicalization: {exc}"
        ) from exc

    if recomputed != commit_hash:
        raise IntegrityError(
            f"Commit JCS SHA-256 mismatch: computed {recomputed!r}, recorded {commit_hash!r}"
        )

    return CommitManifest(
        format_version=FORMAT_VERSION,
        dataset_name=valid_name,
        hash=commit_hash,
        parent_hash=parent_hash,
        message=message,
        timestamp=timestamp,
        tags=tuple(tags_list),
        metadata=freeze_json_value(raw_meta),
        files=MappingProxyType(parsed_files),
    )


def serialize_commit_manifest(
    manifest: CommitManifest,
    *,
    max_bytes: int = COMMIT_MAX_BYTES,
) -> bytes:
    """Validate invariants and encode CommitManifest using JCS UTF-8 bytes."""
    if type(max_bytes) is not int or max_bytes < 1:
        raise ValueError("max_bytes must be an int >= 1")
    if (
        type(manifest.format_version) is not int
        or manifest.format_version != FORMAT_VERSION
    ):
        raise ValueError(f"CommitManifest format_version must be {FORMAT_VERSION}")
    validate_dataset_name(manifest.dataset_name)
    validate_sha256(manifest.hash)
    if manifest.parent_hash is not None:
        validate_sha256(manifest.parent_hash)
        if manifest.parent_hash == manifest.hash:
            raise ValueError("Commit parent_hash cannot equal hash")
    validate_message(manifest.message, error_cls=ValueError)
    seen_tags: set[str] = set()
    for tag in manifest.tags:
        validate_tag(tag, error_cls=ValueError)
        if tag in seen_tags:
            raise ValueError(f"Duplicate tag in CommitManifest: {tag!r}")
        seen_tags.add(tag)
    if not isinstance(manifest.metadata, Mapping):
        raise ValueError("CommitManifest metadata must be a Mapping")
    check_manifest_path_invariants(manifest.files.keys())
    for logical_path, entry in manifest.files.items():
        validate_sha256(entry.hash)
        if type(entry.size) is not int or entry.size < 0:
            raise ValueError(f"FileEntry {logical_path!r} size must be int >= 0")
        validate_content_type(entry.content_type, error_cls=ValueError)
        if not isinstance(entry.metadata, Mapping):
            raise ValueError(f"FileEntry {logical_path!r} metadata must be a Mapping")

    payload = commit_manifest_to_payload(manifest, include_hash=True)
    encoded = dumps_jcs(payload, max_depth=DEFAULT_MAX_JSON_DEPTH)
    if len(encoded) > max_bytes:
        raise PayloadTooLargeError(
            f"Serialized commit manifest ({len(encoded)} bytes) exceeds max_bytes ({max_bytes})"
        )
    return encoded
