"""Strict RFC 8259 JSON parsing, UTC timestamps, and RFC 8785 (JCS) canonical hashing.

@spec STOR-FMT-010, STOR-FMT-011, STOR-FMT-012, STOR-FMT-013, STOR-FMT-014,
      STOR-FMT-015, STOR-FMT-016, STOR-FMT-017
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any

from kirin.exceptions import CorruptManifestError

DEFAULT_MAX_JSON_DEPTH: int = 32
JCS_MAX_SAFE_INT: int = (1 << 53) - 1  # 9007199254740991
JCS_MIN_SAFE_INT: int = -JCS_MAX_SAFE_INT


def utc_now() -> datetime:
    """Return current timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def format_utc_timestamp(dt: datetime) -> str:
    """Format a timezone-aware datetime as YYYY-MM-DDTHH:MM:SS.ffffffZ (27 ASCII chars)."""
    if not isinstance(dt, datetime) or dt.tzinfo is None:
        raise ValueError("Timestamp must be a timezone-aware datetime")
    return (
        dt.astimezone(timezone.utc)
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


def parse_utc_timestamp(raw: str) -> datetime:
    """Parse strict trailing-'Z' UTC ISO-8601 timestamp."""
    if type(raw) is not str:
        raise CorruptManifestError(f"Timestamp must be a str, got {type(raw).__name__}")
    if not raw.endswith("Z"):
        raise CorruptManifestError(f"Timestamp must end with 'Z': {raw!r}")
    if "T" not in raw:
        raise CorruptManifestError(
            f"Timestamp must use ISO-8601 'T' separator: {raw!r}"
        )
    # Reject explicit leap second ':60'
    time_part = raw.split("T", 1)[1][:-1]
    if time_part.startswith(("24:",)) or ":60" in time_part:
        raise CorruptManifestError(f"Invalid leap second in timestamp: {raw!r}")
    try:
        parsed = datetime.fromisoformat(raw[:-1] + "+00:00")
    except ValueError as exc:
        raise CorruptManifestError(f"Invalid UTC timestamp {raw!r}") from exc
    if parsed.tzinfo != timezone.utc:
        raise CorruptManifestError(f"Timestamp is not UTC: {raw!r}")
    return parsed


def reject_json_constant(token: str) -> Any:
    """Reject non-RFC-8259 JSON constants (NaN, Infinity, -Infinity)."""
    raise CorruptManifestError(f"Non-RFC-8259 JSON constant rejected: {token!r}")


def parse_strict_float(token: str) -> float:
    """Parse JSON float and reject overflow into non-finite inf/-inf."""
    val = float(token)
    if not math.isfinite(val):
        raise CorruptManifestError(f"Non-finite JSON float rejected: {token!r}")
    return val


def parse_strict_int(token: str) -> int:
    """Parse JSON integer and enforce IEEE-754 safe-integer domain."""
    val = int(token)
    if val < JCS_MIN_SAFE_INT or val > JCS_MAX_SAFE_INT:
        raise CorruptManifestError(
            f"Integer outside IEEE-754 safe range rejected: {token!r}"
        )
    return val


def reject_duplicate_object_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Build dict from JSON object pairs, raising CorruptManifestError on duplicate keys."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise CorruptManifestError(f"Duplicate JSON object key: {key!r}")
        result[key] = value
    return result


def check_container_depth(
    value: Any,
    *,
    max_depth: int,
    current_depth: int,
    error_cls: type[Exception],
) -> None:
    """Verify container nesting depth (root container = 1) does not exceed max_depth."""
    if isinstance(value, Mapping):
        if current_depth > max_depth:
            raise error_cls(f"JSON nesting depth exceeds maximum {max_depth}")
        for child in value.values():
            check_container_depth(
                child,
                max_depth=max_depth,
                current_depth=current_depth + 1,
                error_cls=error_cls,
            )
    elif isinstance(value, (list, tuple)):
        if current_depth > max_depth:
            raise error_cls(f"JSON nesting depth exceeds maximum {max_depth}")
        for child in value:
            check_container_depth(
                child,
                max_depth=max_depth,
                current_depth=current_depth + 1,
                error_cls=error_cls,
            )


def parse_strict_json(
    raw: bytes, *, max_depth: int = DEFAULT_MAX_JSON_DEPTH
) -> dict[str, Any]:
    """Parse strict RFC 8259 UTF-8 JSON object without BOM, dups, NaN, or deep nesting."""
    if raw.startswith(b"\xef\xbb\xbf"):
        raise CorruptManifestError("UTF-8 BOM is not allowed in Kirin manifests")
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise CorruptManifestError("Manifest is not valid UTF-8") from exc

    try:
        parsed = json.loads(
            text,
            parse_constant=reject_json_constant,
            parse_float=parse_strict_float,
            parse_int=parse_strict_int,
            object_pairs_hook=reject_duplicate_object_keys,
        )
    except CorruptManifestError:
        raise
    except (json.JSONDecodeError, RecursionError, ValueError) as exc:
        raise CorruptManifestError(f"Malformed JSON manifest: {exc}") from exc

    if type(parsed) is not dict:
        raise CorruptManifestError("Manifest top-level JSON value must be an object")

    check_container_depth(
        parsed,
        max_depth=max_depth,
        current_depth=1,
        error_cls=CorruptManifestError,
    )
    return parsed


def format_jcs_float(value: float) -> str:
    """Format an IEEE-754 finite float per RFC 8785 Section 3.2.2.3 (ES6 Number::toString)."""
    if not math.isfinite(value):
        raise ValueError(f"Non-finite float cannot be serialized to JCS: {value!r}")
    if value == 0.0:
        return "0"

    sign = "-" if value < 0 else ""
    abs_val = abs(value)

    # Python's repr(float) uses David Gay's shortest-decimal algorithm matching ES6 digits.
    raw = repr(abs_val)
    if "e" in raw or "E" in raw:
        mantissa_str, exp_str = raw.lower().split("e", 1)
        exp = int(exp_str)
    else:
        mantissa_str = raw
        exp = 0

    if "." in mantissa_str:
        int_part, frac_part = mantissa_str.split(".", 1)
        digits = int_part + frac_part
        # n is the position of the decimal point relative to the left of digits
        n = len(int_part) + exp
    else:
        digits = mantissa_str
        n = len(digits) + exp

    # Strip leading zeros and adjust n, then strip trailing zeros
    stripped_leading = digits.lstrip("0")
    n -= len(digits) - len(stripped_leading)
    digits = stripped_leading.rstrip("0")
    k = len(digits)

    if k <= n <= 21:
        return sign + digits + ("0" * (n - k))
    if 0 < n <= 21:
        return sign + digits[:n] + "." + digits[n:]
    if -6 < n <= 0:
        return sign + "0." + ("0" * (-n)) + digits

    # Scientific notation (n <= -6 or n > 21)
    exp_val = n - 1
    exp_sign = "+" if exp_val >= 0 else "-"
    if k == 1:
        return f"{sign}{digits}e{exp_sign}{abs(exp_val)}"
    return f"{sign}{digits[0]}.{digits[1:]}e{exp_sign}{abs(exp_val)}"


def utf16_sort_key(key: str) -> bytes:
    """Return RFC 8785 Section 3.2.3 UTF-16BE code-unit sort key for an object property."""
    return key.encode("utf-16-be", errors="strict")


def encode_jcs_value(value: Any, *, max_depth: int, depth: int) -> str:
    """Recursively encode a JSON value to RFC 8785 canonical JSON string."""
    if value is None:
        return "null"
    if type(value) is bool:
        return "true" if value else "false"
    if type(value) is int:
        if value < JCS_MIN_SAFE_INT or value > JCS_MAX_SAFE_INT:
            raise ValueError(
                f"Integer {value} outside RFC 8785 safe range "
                f"[{JCS_MIN_SAFE_INT}, {JCS_MAX_SAFE_INT}]"
            )
        return str(value)
    if type(value) is float:
        return format_jcs_float(value)
    if type(value) is str:
        try:
            value.encode("utf-8", errors="strict")
        except UnicodeEncodeError as exc:
            raise ValueError("JCS strings must be valid UTF-8") from exc
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        if depth > max_depth:
            raise ValueError(f"JSON nesting depth exceeds maximum {max_depth}")
        items = [
            encode_jcs_value(item, max_depth=max_depth, depth=depth + 1)
            for item in value
        ]
        return "[" + ",".join(items) + "]"
    if isinstance(value, Mapping):
        if depth > max_depth:
            raise ValueError(f"JSON nesting depth exceeds maximum {max_depth}")
        for k in value:
            if type(k) is not str:
                raise ValueError(
                    f"JSON object keys must be str, got {type(k).__name__}"
                )
        sorted_keys = sorted(value.keys(), key=utf16_sort_key)
        parts = [
            f"{encode_jcs_value(k, max_depth=max_depth, depth=depth + 1)}:"
            f"{encode_jcs_value(value[k], max_depth=max_depth, depth=depth + 1)}"
            for k in sorted_keys
        ]
        return "{" + ",".join(parts) + "}"
    raise ValueError(f"Unsupported type for JCS serialization: {type(value).__name__}")


def dumps_jcs(value: Any, *, max_depth: int = DEFAULT_MAX_JSON_DEPTH) -> bytes:
    """Serialize a JSON value (supporting Mapping/tuple/list) to RFC 8785 UTF-8 bytes."""
    if type(max_depth) is not int or max_depth < 1:
        raise ValueError("max_depth must be an int >= 1")
    return encode_jcs_value(value, max_depth=max_depth, depth=1).encode(
        "utf-8", errors="strict"
    )


def compute_commit_hash(payload_without_hash: Mapping[str, Any]) -> str:
    """Return 64-char lowercase hex SHA-256 of dumps_jcs(payload_without_hash)."""
    jcs_bytes = dumps_jcs(payload_without_hash, max_depth=DEFAULT_MAX_JSON_DEPTH)
    return hashlib.sha256(jcs_bytes).hexdigest()


def freeze_json_value(value: Any) -> Any:
    """Recursively freeze dicts to MappingProxyType and lists to tuples."""
    if isinstance(value, Mapping):
        return MappingProxyType({k: freeze_json_value(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(freeze_json_value(item) for item in value)
    return value
