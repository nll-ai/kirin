"""Pure, type-strict metadata and tag query helpers for Kirin commits.

@spec API-QRY-001, API-QRY-002, API-QRY-003, API-QRY-004, API-QRY-005,
      API-QRY-006, API-QRY-007, API-QRY-008, API-QRY-009, API-QRY-010,
      API-QRY-011, API-QRY-012, API-QRY-030
"""

from __future__ import annotations

import math
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, TypeAlias

from kirin.storage.canonical_json import dumps_jcs

if TYPE_CHECKING:
    from kirin.api.commit import Commit

MetadataPredicate: TypeAlias = Callable[[Mapping[str, Any]], bool]

MISSING = object()


def parse_key_path(key_path: str) -> tuple[str, ...]:
    """Validate and split a dotted metadata key path once."""
    if type(key_path) is not str:
        raise TypeError(f"key_path must be a str, got {type(key_path).__name__}")
    if not key_path:
        raise ValueError("key_path cannot be empty")
    parts = tuple(key_path.split("."))
    if any(p == "" for p in parts):
        raise ValueError(f"key_path contains empty segment: {key_path!r}")
    return parts


def lookup_segments(metadata: Mapping[str, Any], segments: tuple[str, ...]) -> Any:
    """Resolve pre-split dotted segments across Mapping levels, returning MISSING."""
    current: Any = metadata
    for seg in segments:
        if not isinstance(current, Mapping) or seg not in current:
            return MISSING
        current = current[seg]
    return current


def get_metadata_value(
    metadata: Mapping[str, Any],
    key_path: str,
    default: Any = None,
) -> Any:
    """Get a nested metadata value via dotted key_path, returning default if absent."""
    segments = parse_key_path(key_path)
    value = lookup_segments(metadata, segments)
    return default if value is MISSING else value


def metadata_exists(key_path: str) -> MetadataPredicate:
    """Return predicate matching when key_path exists (even if its value is None)."""
    segments = parse_key_path(key_path)

    def predicate(metadata: Mapping[str, Any]) -> bool:
        return lookup_segments(metadata, segments) is not MISSING

    return predicate


def metadata_equals(key_path: str, expected: Any) -> MetadataPredicate:
    """Return JCS-type-strict equality predicate (1 != True, 0 != False)."""
    segments = parse_key_path(key_path)
    expected_jcs = dumps_jcs(expected)

    def predicate(metadata: Mapping[str, Any]) -> bool:
        actual = lookup_segments(metadata, segments)
        if actual is MISSING:
            return False
        try:
            return dumps_jcs(actual) == expected_jcs
        except ValueError:
            return False

    return predicate


def metadata_in(key_path: str, allowed: Collection[Any]) -> MetadataPredicate:
    """Return JCS-type-strict membership predicate materialized eagerly."""
    segments = parse_key_path(key_path)
    if isinstance(allowed, (str, bytes)):
        raise TypeError(
            "allowed must be a collection of values, not a bare str or bytes"
        )
    allowed_jcs = frozenset(dumps_jcs(item) for item in allowed)

    def predicate(metadata: Mapping[str, Any]) -> bool:
        actual = lookup_segments(metadata, segments)
        if actual is MISSING:
            return False
        try:
            return dumps_jcs(actual) in allowed_jcs
        except ValueError:
            return False

    return predicate


def validate_numeric_threshold(threshold: Any) -> int | float:
    """Reject bool and non-finite thresholds at numeric predicate construction."""
    if type(threshold) not in (int, float) or not math.isfinite(threshold):
        raise ValueError(
            f"Numeric threshold must be a finite int or float (not bool): {threshold!r}"
        )
    return threshold


def is_finite_number(value: Any) -> bool:
    """Return True iff value is an exact int or float (not bool) and finite."""
    return type(value) in (int, float) and math.isfinite(value)


def metadata_gt(key_path: str, threshold: int | float) -> MetadataPredicate:
    """Return numeric strict greater-than predicate excluding bool values."""
    segments = parse_key_path(key_path)
    bound = validate_numeric_threshold(threshold)

    def predicate(metadata: Mapping[str, Any]) -> bool:
        actual = lookup_segments(metadata, segments)
        return actual is not MISSING and is_finite_number(actual) and actual > bound

    return predicate


def metadata_gte(key_path: str, threshold: int | float) -> MetadataPredicate:
    """Return numeric greater-than-or-equal predicate excluding bool values."""
    segments = parse_key_path(key_path)
    bound = validate_numeric_threshold(threshold)

    def predicate(metadata: Mapping[str, Any]) -> bool:
        actual = lookup_segments(metadata, segments)
        return actual is not MISSING and is_finite_number(actual) and actual >= bound

    return predicate


def metadata_lt(key_path: str, threshold: int | float) -> MetadataPredicate:
    """Return numeric strict less-than predicate excluding bool values."""
    segments = parse_key_path(key_path)
    bound = validate_numeric_threshold(threshold)

    def predicate(metadata: Mapping[str, Any]) -> bool:
        actual = lookup_segments(metadata, segments)
        return actual is not MISSING and is_finite_number(actual) and actual < bound

    return predicate


def metadata_lte(key_path: str, threshold: int | float) -> MetadataPredicate:
    """Return numeric less-than-or-equal predicate excluding bool values."""
    segments = parse_key_path(key_path)
    bound = validate_numeric_threshold(threshold)

    def predicate(metadata: Mapping[str, Any]) -> bool:
        actual = lookup_segments(metadata, segments)
        return actual is not MISSING and is_finite_number(actual) and actual <= bound

    return predicate


def find_commits(
    commits: Iterable[Commit],
    *,
    tags: Sequence[str] | None = None,
    metadata_filter: MetadataPredicate | None = None,
    limit: int | None = None,
) -> list[Commit]:
    """Filter an iterable of Commits lazily by tags and metadata_filter."""
    if limit is not None and (type(limit) is not int or limit < 0):
        raise ValueError("limit must be an int >= 0 or None")
    if tags is not None and isinstance(tags, (str, bytes)):
        raise TypeError("tags must be a sequence of strings, not a bare str or bytes")

    required_tags = tuple(tags) if tags is not None else ()
    if limit == 0:
        return []

    matches: list[Commit] = []
    for commit in commits:
        if required_tags and not all(tag in commit.tags for tag in required_tags):
            continue
        if metadata_filter is not None and not metadata_filter(commit.metadata):
            continue
        matches.append(commit)
        if limit is not None and len(matches) >= limit:
            break
    return matches


__all__ = [
    "MetadataPredicate",
    "find_commits",
    "get_metadata_value",
    "metadata_equals",
    "metadata_exists",
    "metadata_gt",
    "metadata_gte",
    "metadata_in",
    "metadata_lt",
    "metadata_lte",
]
