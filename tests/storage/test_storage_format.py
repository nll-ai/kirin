"""Tests for Format v1 storage layout, validators, JCS hashing, and manifests."""

import hashlib
import json
from datetime import datetime, timezone
from types import MappingProxyType

import pytest

from kirin.exceptions import (
    CorruptManifestError,
    IntegrityError,
    InvalidPathError,
    PayloadTooLargeError,
    UnsupportedFormatError,
)
from kirin.storage.canonical_json import (
    compute_commit_hash,
    dumps_jcs,
    format_utc_timestamp,
    freeze_json_value,
    parse_strict_json,
    parse_utc_timestamp,
    utc_now,
)
from kirin.storage.layout import (
    blob_key,
    blobs_prefix,
    commit_key,
    commits_prefix,
    dataset_prefix,
    datasets_prefix,
    head_key,
    is_mutable_head_key,
    normalize_logical_path,
    probe_key,
    validate_dataset_name,
    validate_sha256,
    validate_storage_key,
    validate_storage_prefix,
)
from kirin.storage.manifests import (
    COMMIT_MAX_BYTES,
    FORMAT_VERSION,
    HEAD_MAX_BYTES,
    CommitManifest,
    FileEntry,
    HeadManifest,
    commit_manifest_to_payload,
    parse_commit_manifest,
    parse_head_manifest,
    serialize_commit_manifest,
    serialize_head_manifest,
)

VALID_HASH_A = hashlib.sha256(b"payload-a").hexdigest()
VALID_HASH_B = hashlib.sha256(b"payload-b").hexdigest()


# @spec STOR-FMT-001
def test_validators_reject_non_str_with_type_error():
    """All storage string validators reject non-str inputs with TypeError."""
    for fn in (
        validate_storage_key,
        validate_storage_prefix,
        validate_dataset_name,
        normalize_logical_path,
        validate_sha256,
    ):
        for bad in (123, None, b"bytes", ["a"]):
            with pytest.raises(TypeError):
                fn(bad)  # type: ignore[arg-type]


# @spec STOR-FMT-002
def test_control_bidi_and_surrogate_rejection():
    """Keys and logical paths reject Cc/Cf/Cs characters and lone surrogates."""
    bad_strings = [
        "a\x00b",
        "a\nb",
        "a\x7fb",
        "a\x85b",
        "a\u202eb",  # RTL override (Cf)
        "\ufeffabc",  # BOM (Cf)
        "a\ud800b",  # lone surrogate (Cs)
    ]
    for bad in bad_strings:
        with pytest.raises(InvalidPathError):
            validate_storage_key(bad)
        with pytest.raises(InvalidPathError):
            normalize_logical_path(bad)


# @spec STOR-FMT-003
def test_validate_storage_key_rules():
    """Storage key validation blocks traversal, locks, probe abuses, and head aliases."""
    assert validate_storage_key("blobs/ab/cdef") == "blobs/ab/cdef"
    assert (
        validate_storage_key(f".kirin-probe/{'a' * 32}") == f".kirin-probe/{'a' * 32}"
    )
    assert (
        validate_storage_key("datasets/sales/head.json") == "datasets/sales/head.json"
    )

    invalid = [
        "",
        "/leading",
        "trailing/",
        "double//slash",
        "back\\slash",
        ".",
        "..",
        "a/../b",
        "a/./b",
        ".kirin-locks",
        ".kirin-locks/abc.lock",
        ".KIRIN-LOCKS/abc.lock",
        ".kirin-locks./abc.lock",
        ".kirin-probe",
        ".kirin-probe/nothex",
        ".kirin-probe/" + "A" * 32,
        ".kirin-probe/" + "a" * 32 + "/nested",
        ".KIRIN-PROBE/" + "a" * 32,
        "datasets/sales/HEAD.JSON",
        "DATASETS/sales/head.json",
        "datasets/SALES/head.json",
        "datasets/sales./head.json",
        "datasets/sales/head.json.",
    ]
    for bad in invalid:
        with pytest.raises(InvalidPathError, match="."):
            validate_storage_key(bad)


# @spec STOR-FMT-004
def test_validate_storage_prefix_rules():
    """Prefix validation strips at most one slash and blocks reserved prefixes."""
    assert validate_storage_prefix("") is None
    assert validate_storage_prefix("datasets") == "datasets"
    assert validate_storage_prefix("datasets/") == "datasets"
    assert validate_storage_prefix("datasets/sales/") == "datasets/sales"

    for bad in (
        "/",
        "///",
        "datasets//",
        ".kirin-locks",
        ".KIRIN-LOCKS/",
        ".kirin-locks./sub",
        ".kirin-probe",
        ".kirin-probe/",
        f".kirin-probe/{'a' * 32}",
    ):
        with pytest.raises(InvalidPathError):
            validate_storage_prefix(bad)


# @spec STOR-FMT-005
def test_validate_dataset_name_rules():
    """Dataset names are lowercase ASCII without trailing dots or Windows devices."""
    assert validate_dataset_name("sales_2026-q4.v1") == "sales_2026-q4.v1"
    assert validate_dataset_name("a" * 128) == "a" * 128

    for bad in (
        "",
        "Sales",
        "sales\n",
        ".hidden",
        "trailing.",
        "with space",
        "a/b",
        "a" * 129,
        "con",
        "nul.v1",
        "prn",
        "aux",
        "com1",
        "lpt9.data",
    ):
        with pytest.raises(InvalidPathError):
            validate_dataset_name(bad)


# @spec STOR-FMT-006
def test_normalize_logical_path_rules():
    """Logical paths normalize to NFC and reject cross-platform unsafe names."""
    # NFD -> NFC normalization
    nfd = "raw/cafe\u0301.csv"
    nfc = "raw/caf\u00e9.csv"
    assert normalize_logical_path(nfd) == nfc
    assert normalize_logical_path("a/b/c.parquet") == "a/b/c.parquet"

    for bad in (
        "",
        "/abs.csv",
        "dir/",
        "a//b",
        "a\\b",
        ".",
        "..",
        "a/../b",
        "a/./b",
        "raw/file:ads",
        "raw/a<b.csv",
        "raw/a>b.csv",
        'raw/a"b.csv',
        "raw/a|b.csv",
        "raw/a?b.csv",
        "raw/a*b.csv",
        "raw/trailing.",
        "raw/trailing ",
        "raw/CON",
        "raw/NUL.parquet",
        "raw/com1.txt",
        "a" * 256,
        "/".join(["a" * 200] * 6),  # > 1024 UTF-8 bytes
    ):
        with pytest.raises(InvalidPathError):
            normalize_logical_path(bad)


# @spec STOR-FMT-007, STOR-FMT-008, STOR-FMT-009
def test_layout_builders_and_mutable_head_check():
    """Layout builders validate inputs and construct Format v1 keys."""
    assert blobs_prefix() == "blobs"
    assert datasets_prefix() == "datasets"
    assert blob_key(VALID_HASH_A) == f"blobs/{VALID_HASH_A[:2]}/{VALID_HASH_A[2:]}"
    assert dataset_prefix("sales") == "datasets/sales"
    assert head_key("sales") == "datasets/sales/head.json"
    assert commits_prefix("sales") == "datasets/sales/commits"
    assert (
        commit_key("sales", VALID_HASH_A)
        == f"datasets/sales/commits/{VALID_HASH_A}.json"
    )
    assert probe_key("a" * 32) == f".kirin-probe/{'a' * 32}"

    with pytest.raises(InvalidPathError):
        validate_sha256(VALID_HASH_A + "\n")
    with pytest.raises(InvalidPathError):
        validate_sha256(VALID_HASH_A.upper())
    with pytest.raises(InvalidPathError):
        blob_key("short")
    with pytest.raises(InvalidPathError):
        head_key("INVALID")
    with pytest.raises(InvalidPathError):
        probe_key("not-32-hex")

    assert is_mutable_head_key("datasets/sales/head.json") is True
    assert is_mutable_head_key("datasets/SALES/head.json") is False
    assert is_mutable_head_key("datasets/con/head.json") is False
    assert is_mutable_head_key("datasets/sales/commits/a.json") is False
    assert is_mutable_head_key("blobs/ab/cd") is False


# @spec STOR-FMT-010, STOR-FMT-011, STOR-FMT-012
def test_parse_strict_json_and_format_version_dispatch():
    """Strict JSON rejects BOM, NaN, overflow floats, unsafe ints, dups, deep nesting."""
    valid = parse_strict_json(b'{"format_version": 1, "x": 42}')
    assert valid == {"format_version": 1, "x": 42}

    bad_payloads = [
        b'\xef\xbb\xbf{"format_version": 1}',  # BOM
        b"\xff\xfe",  # invalid UTF-8
        b'{"a": NaN}',
        b'{"a": Infinity}',
        b'{"a": -Infinity}',
        b'{"a": 1e400}',  # overflow float -> inf
        f'{{"a": {2**53}}}'.encode(),  # outside safe int
        f'{{"a": {-(2**53)}}}'.encode(),
        b'{"a": 1, "a": 2}',  # duplicate keys
        b"[1, 2, 3]",  # non-dict root
        b'{"a":' * 33 + b"1" + b"}" * 33,  # depth > 32
    ]
    for raw in bad_payloads:
        with pytest.raises(CorruptManifestError):
            parse_strict_json(raw)

    # Exact depth == 32 is accepted (root=1 + 31 nested dicts = 32)
    at_limit = b'{"a":' * 31 + b'{"b": 1}' + b"}" * 31
    assert isinstance(parse_strict_json(at_limit, max_depth=32), dict)

    # format_version bool/float/missing -> CorruptManifestError; int != 1 -> Unsupported
    for bad_ver in (True, False, 1.0, "1", None):
        raw = json.dumps({"format_version": bad_ver}).encode()
        with pytest.raises(CorruptManifestError):
            parse_head_manifest(raw, dataset_name="sales")

    raw_v2 = json.dumps(
        {
            "format_version": 2,
            "dataset_name": "sales",
            "description": "",
            "head": None,
            "commit_count": 0,
            "updated_at": format_utc_timestamp(utc_now()),
        }
    ).encode()
    with pytest.raises(UnsupportedFormatError):
        parse_head_manifest(raw_v2, dataset_name="sales")


# @spec STOR-FMT-013, STOR-FMT-014
def test_utc_timestamp_formatting_and_parsing():
    """UTC timestamp grammar enforces exact 27-char Z-suffixed microseconds."""
    dt = datetime(2026, 12, 11, 18, 30, 0, 123456, tzinfo=timezone.utc)
    formatted = format_utc_timestamp(dt)
    assert formatted == "2026-12-11T18:30:00.123456Z"
    assert len(formatted) == 27
    assert parse_utc_timestamp(formatted) == dt

    for bad in (
        123,
        "2026-12-11T18:30:00.123456+00:00",
        "2026-12-11T18:30:00.123456",
        "2026-12-11T18:30:60.000000Z",
        "not-a-timestampZ",
    ):
        with pytest.raises(CorruptManifestError):
            parse_utc_timestamp(bad)  # type: ignore[arg-type]


# @spec STOR-FMT-015, STOR-FMT-016, STOR-FMT-017
def test_jcs_canonical_serialization_and_freezing():
    """RFC 8785 JCS sorting (UTF-16 code units), number formatting, and deep freeze."""
    # RFC 8785 Appendix B UTF-16 sorting vector:
    # U+20AC (0x20AC) < U+1F600 (surrogate 0xD83D) < U+FB33 (0xFB33)
    obj = {"\ufb33": 1, "\U0001f600": 2, "\u20ac": 3}
    encoded = dumps_jcs(obj).decode("utf-8")
    assert encoded == '{"\u20ac":3,"\U0001f600":2,"\ufb33":1}'

    # ES6 number formatting
    assert dumps_jcs(-0.0) == b"0"
    assert dumps_jcs(1.0) == b"1"
    assert dumps_jcs(1e-6) == b"0.000001"
    assert dumps_jcs(1e-7) == b"1e-7"
    assert dumps_jcs(1e20) == b"100000000000000000000"
    assert dumps_jcs(1e21) == b"1e+21"
    assert dumps_jcs({"b": True, "i": 1}) == b'{"b":true,"i":1}'

    # Rejects NaN, Inf, unsafe ints, depth overflow, non-JSON types
    for bad in (float("nan"), float("inf"), 2**53, -(2**53), {1, 2}):
        with pytest.raises(ValueError):
            dumps_jcs({"v": bad})

    nested: dict = {"x": 1}
    for _ in range(32):
        nested = {"n": nested}
    with pytest.raises(ValueError):
        dumps_jcs(nested, max_depth=32)

    # compute_commit_hash binds dataset_name
    p1 = {
        "format_version": 1,
        "dataset_name": "ds_a",
        "parent_hash": None,
        "message": "init",
        "timestamp": "2026-12-11T18:30:00.000000Z",
        "tags": [],
        "metadata": {},
        "files": {},
    }
    p2 = {**p1, "dataset_name": "ds_b"}
    assert compute_commit_hash(p1) != compute_commit_hash(p2)

    frozen = freeze_json_value({"a": [1, {"b": 2}]})
    assert isinstance(frozen, MappingProxyType)
    assert frozen["a"] == (1, MappingProxyType({"b": 2}))
    with pytest.raises(TypeError):
        frozen["a"] = 9  # type: ignore[index]


# @spec STOR-FMT-020, STOR-FMT-021
def test_head_manifest_roundtrip_and_invariants():
    """HeadManifest validates schema, biconditional head/count, and 64 KiB cap."""
    now = utc_now()
    head = HeadManifest(
        format_version=FORMAT_VERSION,
        dataset_name="sales",
        description="Monthly sales",
        head=None,
        commit_count=0,
        updated_at=now,
    )
    raw = serialize_head_manifest(head)
    parsed = parse_head_manifest(raw, dataset_name="sales")
    assert parsed == head

    # Dataset name mismatch
    with pytest.raises(CorruptManifestError):
        parse_head_manifest(raw, dataset_name="other")

    # Unknown top-level key
    d = json.loads(raw)
    d["extra"] = 1
    with pytest.raises(CorruptManifestError):
        parse_head_manifest(json.dumps(d).encode(), dataset_name="sales")

    # Broken biconditional: head=None with commit_count=1
    d_bad = json.loads(raw)
    d_bad["commit_count"] = 1
    with pytest.raises(CorruptManifestError):
        parse_head_manifest(json.dumps(d_bad).encode(), dataset_name="sales")

    # Control char in description
    with pytest.raises(ValueError):
        serialize_head_manifest(HeadManifest(1, "sales", "bad\x1b[31m", None, 0, now))

    # Oversize head (> HEAD_MAX_BYTES)
    huge = HeadManifest(1, "sales", "x" * HEAD_MAX_BYTES, None, 0, now)
    with pytest.raises(PayloadTooLargeError):
        serialize_head_manifest(huge)


# @spec STOR-FMT-022, STOR-FMT-023, STOR-FMT-024, STOR-FMT-025
def test_commit_manifest_roundtrip_integrity_and_invariants():
    """CommitManifest verifies JCS SHA-256, schema, MIME, and path collisions."""
    now = utc_now()
    entry = FileEntry(
        hash=VALID_HASH_A,
        size=1024,
        content_type="text/csv; charset=utf-8",
        metadata=freeze_json_value({"rows": 10}),
    )
    provisional = CommitManifest(
        format_version=1,
        dataset_name="sales",
        hash=VALID_HASH_A,  # placeholder before compute
        parent_hash=None,
        message="Initial commit",
        timestamp=now,
        tags=("v1",),
        metadata=freeze_json_value({"env": "prod"}),
        files=MappingProxyType({"raw/data.csv": entry}),
    )
    payload_no_hash = commit_manifest_to_payload(provisional, include_hash=False)
    commit_hash = compute_commit_hash(payload_no_hash)
    manifest = CommitManifest(
        format_version=1,
        dataset_name="sales",
        hash=commit_hash,
        parent_hash=None,
        message="Initial commit",
        timestamp=now,
        tags=("v1",),
        metadata=freeze_json_value({"env": "prod"}),
        files=MappingProxyType({"raw/data.csv": entry}),
    )

    raw = serialize_commit_manifest(manifest, max_bytes=COMMIT_MAX_BYTES)
    parsed = parse_commit_manifest(raw, dataset_name="sales", expected_hash=commit_hash)
    assert parsed == manifest
    assert isinstance(parsed.metadata, MappingProxyType)
    assert isinstance(parsed.files["raw/data.csv"].metadata, MappingProxyType)

    # Filename-stem hash mismatch -> IntegrityError
    with pytest.raises(IntegrityError):
        parse_commit_manifest(raw, dataset_name="sales", expected_hash=VALID_HASH_B)

    # Tampered message with old hash -> IntegrityError
    tampered = json.loads(raw)
    tampered["message"] = "Tampered"
    with pytest.raises(IntegrityError):
        parse_commit_manifest(
            json.dumps(tampered).encode(),
            dataset_name="sales",
            expected_hash=commit_hash,
        )

    # Cross-dataset transplant -> CorruptManifestError
    with pytest.raises(CorruptManifestError):
        parse_commit_manifest(raw, dataset_name="other", expected_hash=commit_hash)

    # Unsupported format_version -> UnsupportedFormatError
    v2 = json.loads(raw)
    v2["format_version"] = 2
    with pytest.raises(UnsupportedFormatError):
        parse_commit_manifest(
            json.dumps(v2).encode(),
            dataset_name="sales",
            expected_hash=commit_hash,
        )

    # Bad MIME type -> CorruptManifestError
    bad_mime = json.loads(raw)
    bad_mime["files"]["raw/data.csv"]["content_type"] = "text/csv\r\nX-Bad: 1"
    with pytest.raises(CorruptManifestError):
        parse_commit_manifest(
            json.dumps(bad_mime).encode(),
            dataset_name="sales",
            expected_hash=commit_hash,
        )

    # Case-folded collision in files -> CorruptManifestError
    case_col = json.loads(raw)
    case_col["files"]["raw/DATA.CSV"] = dict(case_col["files"]["raw/data.csv"])
    with pytest.raises(CorruptManifestError):
        parse_commit_manifest(
            json.dumps(case_col).encode(),
            dataset_name="sales",
            expected_hash=commit_hash,
        )

    # Segment-prefix collision (Data vs data/file.csv) -> CorruptManifestError
    pref_col = json.loads(raw)
    pref_col["files"]["RAW"] = dict(pref_col["files"]["raw/data.csv"])
    with pytest.raises(CorruptManifestError):
        parse_commit_manifest(
            json.dumps(pref_col).encode(),
            dataset_name="sales",
            expected_hash=commit_hash,
        )

    # Oversize serialize cap -> PayloadTooLargeError
    with pytest.raises(PayloadTooLargeError):
        serialize_commit_manifest(manifest, max_bytes=16)
