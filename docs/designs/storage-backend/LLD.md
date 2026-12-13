# Storage Backend & On-Disk Format - Low-Level Design

**Created**: 2026-12-11
**HLD Link**: ../../high-level-design.md

## Overview

This document specifies Kirin's foundation layer: the `StorageBackend`
protocol, its default `ObstoreBackend` implementation (wrapping `obstore` /
Apache Arrow's Rust `object_store`), URI and credential resolution, streaming
I/O, atomic conditional writes (including local filesystem CAS emulation),
strict JSON/manifest parsing and serialization, canonical commit-hash
derivation, and the on-disk Format v1 repository layout.

All higher layers (`BlobStore`, `CommitEngine`, `LocalCache`, and the public
Python API) depend strictly on this contract and never import `obstore`
directly.

## Context

Per the [High-Level Design](../../high-level-design.md):

- Kirin uses a pure-Python core backed by `obstore` (Decision 1).
- Blobs live at hash-only paths, commits are immutable JSON manifests with
  deterministic canonical hashes, and dataset heads update via compare-and-swap
  (Decision 2).
- Logical paths in manifests support NFC-normalized POSIX relative paths with
  cross-platform safety and case-folded uniqueness (Decision 3).
- Large files stream in chunks without loading whole files into RAM, with
  verified integrity checks (Decision 4).
- Catalog garbage collection requires quiescence, lists `blobs/` before
  `datasets/`, and evaluates the grace window strictly against backend
  `ObjectInfo.last_modified` timestamps (Decision 6).
- Repositories are addressed by privileged URI + `storage_options` (excluding
  default `http://`/`https://` routing) or by injecting an already-built store
  or backend, with strict credential scrubbing (Decision 7).

## Component Architecture

```text
┌───────────────────────────────────────────────────────────────────┐
│  Callers: BlobStore, CommitEngine, LocalCache                     │
└───────────────────────────────┬───────────────────────────────────┘
                                │ uses only StorageBackend protocol
┌───────────────────────────────▼───────────────────────────────────┐
│  kirin.storage (pure Python — zero obstore imports)               │
│  - backend.py: StorageBackend Protocol                            │
│  - types.py: ObjectVersion, ObjectInfo, GetResponse,              │
│              ListDelimiterResult                                  │
│  - layout.py: key builders, validators, normalize_logical_path()  │
│  - canonical_json.py: RFC 8785 (JCS) serializer, strict parser,   │
│                       compute_commit_hash()                       │
│  - manifests.py: HeadManifest, CommitManifest, FileEntry,         │
│                  parse/serialize helpers                          │
│  - sanitize.py: sanitize_uri(), scrub_error_text()                │
│  - diagnostics.py: verify_cas_support()                           │
└───────────────────────────────┬───────────────────────────────────┘
                                │
┌───────────────────────────────▼───────────────────────────────────┐
│  kirin.storage.obstore_backend (only module importing obstore)    │
│  - ObstoreBackend (implements StorageBackend)                     │
│  - resolve_backend(root, storage_options) -> StorageBackend       │
│  - from_obstore_meta(), from_obstore_put_result()                 │
│  - LocalCasLock: per-repo .kirin-locks/ OS lock + thread lock     │
│  - LocalSymlinkGuard: component-wise no-symlink containment check │
│  - ObstoreStreamReader: context-managed chunked reader            │
└───────────────────────────────────────────────────────────────────┘
```

`kirin.storage.__init__` re-exports `resolve_backend` lazily (or directly from
`obstore_backend`) while `kirin.storage.backend` remains completely free of
`obstore` imports.

## On-Disk Format (Format v1)

### Directory and Key Layout

All keys are relative to the catalog root prefix configured on the backend:

```text
<root>/
├── blobs/
│   └── <sha256[:2]>/
│       └── <sha256[2:]>             # Immutable raw bytes (no filename)
├── datasets/
│   └── <dataset_name>/
│       ├── head.json                # Bounded (<=64 KiB) CAS metadata record
│       └── commits/
│           └── <commit_hash>.json   # Immutable snapshot manifest
├── .kirin-locks/                    # Local filesystem only (internal)
│   └── <sha256(key)>.lock           # Never listed, never synced to cloud
└── .kirin-probe/                    # Ephemeral diagnostic scratch prefix
    └── <uuid4_hex>                  # Excluded from listings; cleaned up
```

Key construction helpers (in `kirin.storage.layout`). Every parameterized
builder validates its inputs via `validate_sha256()` or
`validate_dataset_name()` before formatting:

| Helper | Input Validation | Output Key |
| --- | --- | --- |
| `blob_key(sha256_hex)` | `validate_sha256(sha256_hex)` | `blobs/{h[:2]}/{h[2:]}` |
| `blobs_prefix()` | none | `blobs` |
| `datasets_prefix()` | none | `datasets` |
| `dataset_prefix(name)` | `validate_dataset_name(name)` | `datasets/{name}` (reserved for dataset-scoped inspection/utilities) |
| `head_key(name)` | `validate_dataset_name(name)` | `datasets/{name}/head.json` |
| `commits_prefix(name)` | `validate_dataset_name(name)` | `datasets/{name}/commits` |
| `commit_key(name, commit_hash)` | `validate_dataset_name` + `validate_sha256` | `datasets/{name}/commits/{commit_hash}.json` |
| `probe_key(token)` | `re.fullmatch(r"[0-9a-f]{32}", token)` | `.kirin-probe/{token}` |
| `is_mutable_head_key(key)` | none | `True` iff key matches `datasets/<valid_name>/head.json` |
| `is_internal_hidden_path(path)` | none | `True` iff first segment after `rstrip(". ").casefold()` is `.kirin-locks` or `.kirin-probe` |
| `matches_segment_prefix(path, prefix)` | none | `True` iff `prefix is None` or `path == prefix` or `path.startswith(prefix + "/")` |

Reserved internal top-level prefixes:

- `.kirin-locks`: used exclusively by `ObstoreBackend` for `LocalStore` CAS
  locking. Rejected by `validate_storage_key()` for normal storage operations
  and excluded from `list_prefix()` and `list_with_delimiter()`.
- `.kirin-probe`: used exclusively for ephemeral internal probes
  (`verify_cas_support()` and catalog GC's backend-clock probe). Allowed by
  `validate_storage_key()` so any `StorageBackend` implementation works
  uniformly, excluded from `list_prefix()` and `list_with_delimiter()`
  (invisible to GC and catalog scans), and always deleted in `finally`.

### Key, Dataset Name, and Logical Path Rules

All string validators first require `type(s) is str` (else `TypeError`), then
verify strict UTF-8 encodability (`s.encode("utf-8", errors="strict")`, mapping
`UnicodeEncodeError` to `InvalidPathError`) and reject any character whose
Unicode general category is in `{"Cc", "Cf", "Cs"}` (blocking `0x00`–`0x1F`,
`0x7F` DEL, `0x80`–`0x9F` C1 controls, Unicode bidirectional overrides/isolates,
BOM `U+FEFF`, and lone UTF-16 surrogates).

1. **Storage keys** (`validate_storage_key(key: str) -> str`):
   - Must be a non-empty `str` passing the strict UTF-8 and control/bidi check.
   - Must not start or end with `/`, contain `//`, or contain `\`.
   - No path segment may equal `.` or `..`.
   - Reject any key whose
     `first_segment.rstrip(". ").casefold() == ".kirin-locks"`.
   - If `first_segment.rstrip(". ").casefold() == ".kirin-probe"`, allow
     **only** exact `re.fullmatch(r"\.kirin-probe/[0-9a-f]{32}", key)`
     (rejecting bare `.kirin-probe`, uppercase or trailing-dot/space variants,
     or nested keys).
   - If `segments[0].rstrip(". ").casefold() == "datasets"` and
     `len(segments) == 3` and
     `segments[2].rstrip(". ").casefold() == "head.json"`, require exact
     `segments[0] == "datasets"`, `validate_dataset_name(segments[1])`, and
     `segments[2] == "head.json"` (prevents case-insensitive or trailing-dot
     APFS/NTFS aliasing of `head.json` bypassing `is_mutable_head_key()` and
     `LocalCasLock`).
   - Violations raise `InvalidPathError`.
2. **Storage prefixes** (`validate_storage_prefix(prefix: str) -> str | None`):
   - Returns `None` when `prefix == ""` (root listing).
   - Otherwise strips at most **one** trailing `/`
     (`normalized = prefix[:-1] if prefix.endswith("/") else prefix`) and
     passes `normalized` to `validate_storage_key()`. Also rejects any prefix
     whose
     `first_segment.rstrip(". ").casefold() in {".kirin-locks", ".kirin-probe"}`.
     Consequently `"/"`, `"///"`, `"a//"`, `".kirin-locks"`, `".KIRIN-LOCKS"`,
     `".kirin-probe"`, and `".kirin-probe/sub"` all raise `InvalidPathError`.
3. **Dataset names** (`validate_dataset_name(name: str) -> str`):
   - Must match `re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,127}", name)` (strict
     lowercase ASCII with end-of-string semantics; no trailing newline).
   - Must not end with `.`.
   - Base stem before the first `.` must not be a Windows reserved device name:
     `{"con", "prn", "aux", "nul"} | {f"com{i}" for i in range(10)} |
     {f"lpt{i}" for i in range(10)}`.
   - Violations raise `InvalidPathError`.
4. **Logical file paths** (`normalize_logical_path(path: str) -> str`):
   - Must be a non-empty `str` passing the strict UTF-8 and control/bidi check.
   - Normalize to Unicode NFC (`unicodedata.normalize("NFC", path)`).
   - Total UTF-8 byte length must be `<= 1024`.
   - Reject backslashes `\`, leading `/`, trailing `/`, and empty segments
     (`//`).
   - For each `/` segment:
     - UTF-8 byte length must be `<= 255` (POSIX `NAME_MAX`).
     - Reject `.` and `..`.
     - Reject Windows-illegal characters: `<`, `>`, `:`, `"`, `|`, `?`, `*`
       (also blocks NTFS Alternate Data Streams).
     - Reject trailing `.` or trailing ASCII space (`" "`).
     - Reject Windows reserved device names (base stem before first `.`,
       lowercased, checked against the reserved set above).
   - Violations raise `InvalidPathError`.
5. **Cross-file commit manifest path invariants** (enforced on **both** commit
   creation and manifest read):
   - Every key in `commit["files"]` must already equal
     `normalize_logical_path(key)`.
   - **Case-folded NFC uniqueness**: no two entries in `files` may share the
     same `path.casefold()` (preventing silent overwrites on macOS APFS and
     Windows NTFS).
   - **Prefix-collision check**: no entry's case-folded segments may be a strict
     prefix of another entry's case-folded segments (e.g., `Data` and
     `data/file.csv` cannot coexist, while `a` and `a.b/c` can).
6. **SHA-256 hex digests** (`validate_sha256(digest: str) -> str`):
   - Must match `re.fullmatch(r"[0-9a-f]{64}", digest)` (strictly 64 lowercase
     hex chars; no trailing newline).

### Strict JSON Parsing, Timestamp Grammar, and Canonical Commit Hashing

#### Strict RFC 8259 JSON Parsing (`parse_strict_json`)

All persisted manifests (`head.json` and `commits/<hash>.json`) are UTF-8
encoded without BOM. `parse_strict_json(raw: bytes, *, max_depth: int = 32)`
enforces:

1. Reject UTF-8 BOM (`raw.startswith(b"\xef\xbb\xbf")`) -> `CorruptManifestError`.
2. Decode with `raw.decode("utf-8", errors="strict")` -> `CorruptManifestError`.
3. Parse via `json.loads()` with:
   - `parse_constant` rejecting `NaN`, `Infinity`, `-Infinity` ->
     `CorruptManifestError`.
   - `parse_float` verifying `math.isfinite(val)` (catches numeric literals
     like `1e400` that Python parses to `inf` without calling `parse_constant`)
     -> `CorruptManifestError`.
   - `parse_int` verifying `-(2**53 - 1) <= val <= (2**53 - 1)` (IEEE-754
     interoperable integer domain for RFC 8785) -> `CorruptManifestError`.
   - `object_pairs_hook` rejecting duplicate keys in any JSON object ->
     `CorruptManifestError`.
   - Catching `json.JSONDecodeError` and `RecursionError` ->
     `CorruptManifestError`.
4. Verify top-level value is `dict` (root container depth = `1`), walking
   nested `dict`/`list` containers (+1 per level) and raising
   `CorruptManifestError` if any container exceeds `max_depth` (`depth > 32`).
5. All integer schema fields use exact `type(v) is int` checks (never
   `isinstance(v, int)` or `v == 1`, because Python treats `True == 1` and
   `1.0 == 1`).
6. Format version dispatch:
   - Missing or non-int (`type(v) is not int`) `format_version` ->
     `CorruptManifestError`.
   - Integer `format_version != 1` -> `UnsupportedFormatError`.

#### Timestamp Grammar (`utc_now` / `format_utc_timestamp` / `parse_utc_timestamp`)

```python
def utc_now() -> datetime:
    """Return current timezone-aware UTC datetime."""

def format_utc_timestamp(dt: datetime) -> str:
    """Format dt as YYYY-MM-DDTHH:MM:SS.ffffffZ (27 ASCII chars)."""

def parse_utc_timestamp(raw: str) -> datetime:
    """Parse strict trailing-'Z' UTC ISO-8601 timestamp.

    Raises CorruptManifestError on offsets, naive timestamps, or leap seconds.
    """
```

- **Writer format**: always UTC microsecond ISO-8601 with `Z` suffix
  (`YYYY-MM-DDTHH:MM:SS.ffffffZ`, 27 ASCII chars), produced via:

```python
dt.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
```

- **Reader validation**: must be a `str` ending with `"Z"` (rejects naive
  strings and explicit offsets like `+00:00`), must parse via
  `datetime.fromisoformat(s[:-1] + "+00:00")` with `tzinfo == timezone.utc`,
  and must reject leap seconds (`second == 60`). Violations raise
  `CorruptManifestError`.
- **GC clock separation**: `head.updated_at` and `commit.timestamp` record
  committer wall clock for human history display and are **never** used to
  evaluate the catalog GC grace window (GC uses backend
  `ObjectInfo.last_modified`).

#### Canonical Commit-Hash Derivation (RFC 8785 JCS)

```python
def dumps_jcs(
    value: Any,
    *,
    max_depth: int = 32,
) -> bytes:
    """Serialize JSON value (supporting Mapping/tuple/list) to RFC 8785 UTF-8.

    Enforces finite numbers, safe-int domain [-(2**53 - 1), 2**53 - 1],
    UTF-16 key ordering, and container depth <= max_depth (root = 1).
    Raises ValueError on unsupported types, out-of-range numbers, or depth
    overflow.
    """

def compute_commit_hash(payload_without_hash: Mapping[str, Any]) -> str:
    """Return 64-char lowercase hex SHA-256 of dumps_jcs(payload_without_hash)."""

def freeze_json_value(value: Any) -> Any:
    """Recursively freeze dict -> MappingProxyType and list -> tuple."""
```

To guarantee cryptographic tamper-evidence and byte-identical hashes across
Python, Rust (`serde_json_canonicalizer`), and third-party tools:

1. Build the hashable commit object via
   `commit_manifest_to_payload(manifest, include_hash=False)` containing
   **all commit fields except `"hash"`**:
   `format_version`, `dataset_name`, `parent_hash`, `message`, `timestamp`,
   `tags`, `metadata`, and `files`.
   Binding `dataset_name` inside the commit hash prevents cross-dataset commit
   transplantation attacks.
2. Serialize the hashable object to UTF-8 bytes using **RFC 8785 (JSON
   Canonicalization Scheme, JCS)** via `dumps_jcs(..., max_depth=32)`:
   - Reject `NaN`, `Infinity`, `-Infinity`, non-finite floats, non-JSON types,
     integers outside `[-(2**53 - 1), 2**53 - 1]`, and container nesting depth
     `> 32` with `ValueError` (write) or `CorruptManifestError` (read).
   - Normalize `-0.0` to `0`; format IEEE-754 numbers per ES6/RFC 8785 §3.2.2.3.
   - Sort object keys by UTF-16 code unit order (RFC 8785 §3.2.3).
   - Minimal string escaping (RFC 8785 §3.2.2.2), no whitespace between tokens.
3. Compute `commit_hash = hashlib.sha256(jcs_bytes).hexdigest()` (64 lowercase
   hex characters).
4. **Persisted manifest encoding**: Writers serialize commit manifests with
   `dumps_jcs` (including `"hash"`) for deterministic storage, while readers
   accept any valid RFC 8259 JSON encoding and always recompute `dumps_jcs` on
   the parsed object excluding `"hash"` for hash verification.
5. **Mandatory read-time verification** (inside `parse_commit_manifest()`):
   - `commit["dataset_name"] == dataset_name` -> else `CorruptManifestError`.
   - `commit["hash"] == expected_hash` (filename stem) -> else `IntegrityError`.
   - `compute_commit_hash(payload_without_hash) == commit["hash"]` -> else
     `IntegrityError`.

### JSON Schemas & Typed Manifest Models (`kirin.storage.manifests`)

Constants:

- `FORMAT_VERSION: int = 1`
- `HEAD_MAX_BYTES: int = 65_536` (64 KiB — enforced on **both** write and read)
- `COMMIT_MAX_BYTES: int = 67_108_864` (64 MiB default — configurable on read
  and write)

#### `datasets/<dataset_name>/head.json`

```json
{
  "format_version": 1,
  "dataset_name": "sales_monthly",
  "description": "Monthly cleaned sales tables",
  "head": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
  "commit_count": 3,
  "updated_at": "2026-12-11T18:30:00.123456Z"
}
```

| Field | Type | Constraints |
| --- | --- | --- |
| `format_version` | `int` | Exact `type(v) is int and v == 1` |
| `dataset_name` | `str` | Passes `validate_dataset_name()`; matches directory `<dataset_name>` |
| `description` | `str` | Exact `type(v) is str`; strict UTF-8; rejects `{"Cc", "Cf", "Cs"}` except `\n` and `\t`; defaults to `""` |
| `head` | `str \| None` | Validated 64-char hex commit hash, or `null` iff `commit_count == 0` |
| `commit_count` | `int` | Exact `type(v) is int and v >= 0`; `0` iff `head is None`; advisory count of CAS-committed head transitions |
| `updated_at` | `str` | Valid UTC timestamp (`parse_utc_timestamp`) |

Unknown top-level keys are rejected (`CorruptManifestError`).

**Mutation semantics for `head.json`**:

- **Commit transition**: increments `commit_count` by `1`, sets `head` to the
  new `commit_hash`, updates `updated_at`, and swaps via `put_if_match` (or
  `put_if_absent` if no `head.json` exists yet). Unreferenced commit files
  left behind by crashed or CAS-failed writers never affect `commit_count`.
- **Non-commit metadata edit (e.g. `description` update)**: preserves `head`
  and `commit_count` unchanged, updates `description` and `updated_at`, and
  writes via `put_if_match` using the `ObjectVersion` from `get_bytes()`.
- **Write size guard**: `serialize_head_manifest()` raises `PayloadTooLargeError`
  if the UTF-8 encoded JSON exceeds `HEAD_MAX_BYTES` (`65_536` bytes),
  preventing self-bricking heads.

#### `datasets/<dataset_name>/commits/<commit_hash>.json`

```json
{
  "format_version": 1,
  "dataset_name": "sales_monthly",
  "hash": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
  "parent_hash": null,
  "message": "Initial sales snapshot",
  "timestamp": "2026-12-11T18:30:00.123456Z",
  "tags": ["q4", "validated"],
  "metadata": {
    "source": "erp-export"
  },
  "files": {
    "raw/sales.parquet": {
      "hash": "a7ffc6f8bf1ed76651c14756a061d662f580ff4de43b49fa82d80a4b80f8434a",
      "size": 1048576,
      "content_type": "application/vnd.apache.parquet",
      "metadata": {}
    }
  }
}
```

| Field | Type | Constraints |
| --- | --- | --- |
| `format_version` | `int` | Exact `type(v) is int and v == 1` |
| `dataset_name` | `str` | Validated `<dataset_name>`; matches requested dataset |
| `hash` | `str` | Validated 64-char hex; equals filename stem and JCS SHA-256 |
| `parent_hash` | `str \| None` | Validated 64-char hex (and `!= hash`), or `null` for initial commit |
| `message` | `str` | Non-empty, non-whitespace `str` (`<= 65_536` UTF-8 bytes); strict UTF-8; rejects `{"Cc", "Cf", "Cs"}` except `\n` and `\t` |
| `timestamp` | `str` | Valid UTC timestamp (`parse_utc_timestamp`) |
| `tags` | `list[str]` | List of unique non-empty `str` values; strict UTF-8; rejects `{"Cc", "Cf", "Cs"}` |
| `metadata` | `dict[str, Any]` | JSON object (`type(v) is dict`); document depth `<= 32` |
| `files` | `dict[str, FileEntry]` | Map of normalized POSIX logical path -> `FileEntry`; cross-file invariants enforced |

Unknown top-level keys on commit manifests AND unknown keys on `FileEntry` are
both rejected with `CorruptManifestError`.

`FileEntry` fields:

| Field | Type | Constraints |
| --- | --- | --- |
| `hash` | `str` | Validated 64-char hex SHA-256 of raw blob bytes |
| `size` | `int` | Exact `type(v) is int and v >= 0` |
| `content_type` | `str \| None` | Optional MIME type `str` (`<= 255` ASCII chars, `type/subtype` token syntax before optional `;` params, no control/CR/LF/bidi chars) or `null` |
| `metadata` | `dict[str, Any]` | JSON object (defaults to `{}`); document depth `<= 32` |

#### Manifest Dataclasses & Validator Signatures

All parsed and constructed `FileEntry.metadata`, `CommitManifest.metadata`, and
`CommitManifest.files` fields are deeply frozen via `freeze_json_value()`
(`MappingProxyType` and `tuple`) so cached manifests cannot be mutated across
callers.

```python
MESSAGE_MAX_BYTES: int = 65_536
CONTENT_TYPE_MAX_LEN: int = 255

@dataclass(frozen=True)
class FileEntry:
    hash: str
    size: int
    content_type: str | None = None
    metadata: Mapping[str, Any] = field(
        default_factory=lambda: MappingProxyType({})
    )

@dataclass(frozen=True)
class HeadManifest:
    format_version: int
    dataset_name: str
    description: str
    head: str | None
    commit_count: int
    updated_at: datetime

@dataclass(frozen=True)
class CommitManifest:
    format_version: int
    dataset_name: str
    hash: str
    parent_hash: str | None
    message: str
    timestamp: datetime
    tags: tuple[str, ...]
    metadata: Mapping[str, Any]     # deeply frozen MappingProxyType
    files: Mapping[str, FileEntry]  # deeply frozen MappingProxyType

def file_entry_to_payload(entry: FileEntry) -> dict[str, Any]:
    """Convert FileEntry to canonical JSON-ready dict."""

def commit_manifest_to_payload(
    manifest: CommitManifest,
    *,
    include_hash: bool = True,
) -> dict[str, Any]:
    """Convert CommitManifest to JSON-ready dict (tags -> list, timestamp ->
    format_utc_timestamp, files -> {path: file_entry_to_payload(entry)}).
    """

def parse_head_manifest(
    raw: bytes,
    *,
    dataset_name: str,
) -> HeadManifest:
    """Validate strict JSON, schema, and dataset_name match.

    Raises UnsupportedFormatError or CorruptManifestError.
    """

def serialize_head_manifest(manifest: HeadManifest) -> bytes:
    """Validate and encode HeadManifest to UTF-8 JSON bytes.

    Raises ValueError on invalid field values, or PayloadTooLargeError if
    encoded bytes exceed HEAD_MAX_BYTES.
    """

def parse_commit_manifest(
    raw: bytes,
    *,
    dataset_name: str,
    expected_hash: str,
) -> CommitManifest:
    """Validate strict JSON, schema, cross-file path invariants, dataset_name,
    filename-stem hash equality, and recomputed RFC 8785 JCS SHA-256.
    Returns deeply frozen CommitManifest.

    Raises UnsupportedFormatError, CorruptManifestError, or IntegrityError.
    """

def serialize_commit_manifest(
    manifest: CommitManifest,
    *,
    max_bytes: int = COMMIT_MAX_BYTES,
) -> bytes:
    """Validate invariants (including max_depth <= 32 via dumps_jcs) and encode
    CommitManifest using JCS UTF-8 bytes.

    Raises ValueError on invalid schema/depth/numeric values, or
    PayloadTooLargeError if encoded bytes exceed max_bytes.
    """
```

Note on history traversal: callers walking `parent_hash` links must track a
`visited: set[str]` of seen commit hashes and raise `CorruptManifestError` on
any cycle (detailed in the Commit Engine LLD).

## Data Models (`kirin.storage.types`)

All backend value objects are frozen dataclasses (named `ObjectInfo` rather
than `ObjectMeta` to avoid shadowing `obstore.ObjectMeta`):

### `ObjectVersion`

Opaque concurrency token returned by reads, heads, listings, and puts.

| Field | Type | Description |
| --- | --- | --- |
| `e_tag` | `str \| None` | Store ETag token (RFC 9110); must be non-empty when not `None` |
| `version` | `str \| None` | Store object version/generation (cloud) or content SHA-256 (`LocalStore` reads/writes); must be non-empty when not `None` |

Invariant: `__post_init__` rejects empty-string `""` for either field
(`ValueError`). `put_if_match()` enforces at entry for **all** backends that at
least one of `e_tag` or `version` is non-`None` (else raises `ValueError`).

### `ObjectInfo`

| Field | Type | Description |
| --- | --- | --- |
| `path` | `str` | Relative storage key within backend root |
| `size` | `int` | Object size in bytes (`>= 0`) |
| `last_modified` | `datetime` | Timezone-aware UTC modification timestamp |
| `version` | `ObjectVersion` | Concurrency token for CAS updates |

### `GetResponse`

| Field | Type | Description |
| --- | --- | --- |
| `data` | `bytes` | Complete object bytes (for bounded metadata objects) |
| `info` | `ObjectInfo` | Object metadata including its `ObjectVersion` at read time |

### `ListDelimiterResult`

| Field | Type | Description |
| --- | --- | --- |
| `common_prefixes` | `tuple[str, ...]` | Immediate child directory prefixes (without trailing slash) |
| `objects` | `tuple[ObjectInfo, ...]` | Direct child objects under the queried prefix |

### Conversion Helpers (`kirin.storage.obstore_backend`)

`obstore.head()`, `obstore.list()`, and `obstore.put()` return `TypedDict`
mappings (`obstore.ObjectMeta` and `obstore.PutResult`) accessed by dict key,
whereas Kirin's `ObjectInfo` and `ObjectVersion` are frozen dataclasses
accessed by attribute:

```python
def from_obstore_meta(
    raw: obstore.ObjectMeta,
    *,
    version_override: str | None = None,
) -> ObjectInfo:
    ts = raw["last_modified"]
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    else:
        ts = ts.astimezone(timezone.utc)
    ver = (
        version_override if version_override is not None else raw.get("version")
    ) or None
    return ObjectInfo(
        path=raw["path"],
        size=raw["size"],
        last_modified=ts,
        version=ObjectVersion(e_tag=raw.get("e_tag") or None, version=ver),
    )

def from_obstore_put_result(
    raw: obstore.PutResult,
    *,
    version_override: str | None = None,
) -> ObjectVersion:
    ver = (
        version_override if version_override is not None else raw.get("version")
    ) or None
    return ObjectVersion(e_tag=raw.get("e_tag") or None, version=ver)
```

### `ObjectVersion` Population Matrix by Method & Backend

| Method | Cloud Stores & `MemoryStore` | `LocalStore` |
| --- | --- | --- |
| `head(key)` | `(raw.get("e_tag"), raw.get("version"))` | `(raw.get("e_tag"), None)` — O(1) metadata only |
| `list_prefix` / `list_with_delimiter` | `(raw.get("e_tag"), raw.get("version"))` | `(raw.get("e_tag"), None)` — O(1) metadata only |
| `get_bytes(key)` | `(raw.get("e_tag"), raw.get("version"))` | `(raw.get("e_tag"), sha256(data).hexdigest())` — ABA-proof |
| `put_if_absent(key, bytes)` | `(raw.get("e_tag"), raw.get("version"))` | `(raw.get("e_tag"), sha256(data).hexdigest())` — ABA-proof |
| `put_if_absent(key, Iterable[bytes])` | `(raw.get("e_tag"), raw.get("version"))` | `(raw.get("e_tag"), None)` — streamed; digest unknown to backend |
| `put_if_match(key, bytes, expected)` | `(raw.get("e_tag"), raw.get("version"))` | `(raw.get("e_tag"), sha256(data).hexdigest())` — ABA-proof |

**Contract for `CommitEngine`**: `CommitEngine` MUST obtain `head.json`'s CAS
token from `get_bytes()` (or from a prior `put_if_absent`/`put_if_match`
return value), never from `head()`. On `LocalStore`, passing an `e_tag`-only
token obtained from `head()` skips digest verification (ETag-only check,
subject to OS inode/mtime ABA edge cases); tokens from `get_bytes()` /
`put_if_absent(bytes)` / `put_if_match()` always carry the full SHA-256 digest.

## `StorageBackend` Protocol (`kirin.storage.backend`)

Defined as a `@runtime_checkable` `typing.Protocol` with zero `obstore`
imports:

```python
DEFAULT_CHUNK_SIZE: int = 5 * 1024 * 1024   # 5 MiB (matches S3 multipart min)
MAX_CHUNK_SIZE: int = 256 * 1024 * 1024     # 256 MiB upper bound
DEFAULT_BUFFER_SIZE: int = 1024 * 1024      # 1 MiB reader buffer

class StorageBackend(Protocol):
    @property
    def root_uri(self) -> str:
        """Sanitized, canonical string identifier for this backend root.

        Never contains embedded credentials, userinfo, query strings, or
        fragments. Unique per isolated in-memory store instance.
        """
        ...

    def head(self, key: str) -> ObjectInfo:
        """Return metadata for key. Raises ObjectNotFoundError if absent."""
        ...

    def exists(self, key: str) -> bool:
        """Return True if key exists, False if absent."""
        ...

    def get_bytes(
        self,
        key: str,
        *,
        max_bytes: int | None = None,
    ) -> GetResponse:
        """Read entire object and its metadata (for bounded manifests/heads).

        When max_bytes is set (>= 1), raises PayloadTooLargeError before
        buffering if info.size > max_bytes or streamed bytes exceed max_bytes.
        Raises ObjectNotFoundError if absent.
        """
        ...

    def get_stream(
        self,
        key: str,
        *,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
    ) -> AbstractContextManager[Iterator[bytes]]:
        """Stream object bytes in chunks without loading whole object into RAM.

        chunk_size must be in [1, MAX_CHUNK_SIZE] (hint/minimum chunk size;
        yielded chunks may exceed chunk_size and the last chunk may be smaller).
        Raises ObjectNotFoundError if absent.
        """
        ...

    def open_reader(
        self,
        key: str,
        *,
        buffer_size: int = DEFAULT_BUFFER_SIZE,
        size: int | None = None,
    ) -> AbstractContextManager[BinaryIO]:
        """Return a seekable, read-only binary file-like object.

        buffer_size must be in [1, MAX_CHUNK_SIZE].
        size (when provided, >= 0) is the caller-asserted exact total object
        size in bytes, skipping the initial HEAD request: a value larger than
        the true object surfaces a read-time StorageError; a smaller value
        silently truncates reads at size bytes.
        Security note: direct remote range reads are NOT full-blob SHA-256
        verified; higher layers default to verified LocalCache reads.
        Raises ObjectNotFoundError if absent.
        """
        ...

    def put_if_absent(
        self,
        key: str,
        data: bytes | Iterable[bytes],
        *,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
    ) -> ObjectVersion:
        """Atomically create key only if it does not already exist.

        Contract invariant: if an Iterable[bytes] raises an exception before
        exhaustion, the backend MUST abort without creating or publishing key.
        Raises ObjectAlreadyExistsError if key already exists.
        """
        ...

    def put_if_match(
        self,
        key: str,
        data: bytes,
        expected_version: ObjectVersion,
    ) -> ObjectVersion:
        """Atomically overwrite key only if its current version matches.

        Requires at least one of expected_version.e_tag or
        expected_version.version to be non-None (else raises ValueError).
        Raises PreconditionFailedError if key is absent or version mismatches.
        Raises StorageNotSupportedError if backend cannot guarantee CAS.
        """
        ...

    def delete(self, key: str, *, missing_ok: bool = True) -> None:
        """Delete a single object.

        When missing_ok is False, raises ObjectNotFoundError if absent.
        """
        ...

    def delete_many(
        self,
        keys: Sequence[str],
        *,
        missing_ok: bool = True,
    ) -> None:
        """Delete multiple objects, using bulk APIs (chunked <=1000 keys)."""
        ...

    def list_prefix(self, prefix: str = "") -> Iterator[ObjectInfo]:
        """Yield ObjectInfo for all objects under prefix.

        MUST match whole path-segment boundaries only (e.g., "datasets/sales"
        matches "datasets/sales/..." and never "datasets/sales_2025/...").
        Internal ".kirin-locks" and ".kirin-probe" entries are never yielded.
        Mid-iteration backend failures MUST raise StorageError (never silently
        truncate a partial listing).
        """
        ...

    def list_with_delimiter(self, prefix: str = "") -> ListDelimiterResult:
        """List immediate objects and child prefixes under prefix.

        MUST match whole path-segment boundaries only and exclude
        ".kirin-locks" and ".kirin-probe". Raises StorageError on failure.
        """
        ...
```

Protocol-level invariants:

- Every method validates `key` via `validate_storage_key(key)` and `prefix` via
  `validate_storage_prefix(prefix)` before touching the underlying store.
- Parameter bounds (`chunk_size`, `buffer_size` in `[1, MAX_CHUNK_SIZE]`;
  `max_bytes >= 1`; `size >= 0`) are validated upfront, raising `ValueError`.
- There is intentionally **no unconditional `put_overwrite()`** in the protocol.
  Blobs and commits are write-once (`put_if_absent`), and `head.json` is always
  CAS-guarded (`put_if_absent` on creation, `put_if_match` on updates).
- **Upload integrity contract**: `BlobStore` feeds `put_if_absent()` a
  verifying stream over an open file descriptor that recomputes SHA-256 and
  byte count across arbitrary chunk sizes during Pass 2 and raises
  `IntegrityError` before yielding `StopIteration` on mismatch. Combined with
  the abort-on-exception invariant of `put_if_absent()`, a mid-upload source
  mutation can never publish poisoned bytes under `blobs/<h[:2]>/<h[2:]>`.
- **Read integrity boundary**: `StorageBackend` is a byte-addressed layer.
  Full blob SHA-256 and byte-length verification is mandatory in `BlobStore`
  (on full `get_stream()` / `download_to()`) and `LocalCache` (stream to temp
  file -> verify SHA-256 & size -> atomic rename; unlink on mismatch). Direct
  remote `open_reader()` performs unverified range reads and is documented as
  opt-in at higher layers.

## `ObstoreBackend` Design (`kirin.storage.obstore_backend`)

### Trust Boundary, URI Sanitization, and Input Resolution (`resolve_backend`)

Catalog URIs and `storage_options` are **privileged configuration** and must
never be accepted directly from untrusted end users without application-level
scheme, host, CIDR, and redirect allowlisting.

`resolve_backend(root, storage_options=None)` accepts three input types:

1. **Existing `StorageBackend`**: Returned directly (rejects non-empty
   `storage_options` with `StorageConfigError`).
2. **Existing `obstore` `ObjectStore`**: Wrapped in
   `ObstoreBackend(store, root_uri=derive_store_uri(store))` (rejects non-empty
   `storage_options` with `StorageConfigError`). `root_uri` derivation for
   injected stores (ensuring distinct `LocalCache` namespaces):
   - `LocalStore`: canonicalize `resolved = Path(store.prefix).resolve()`,
     `root_uri = sanitize_uri(resolved.as_uri())` (produces `file:///...` on
     POSIX and `file:///C:/...` on Windows).
   - `S3Store` / `GCSStore` / `AzureStore`: build canonical
     `{scheme}://{bucket}[/{prefix}]` from `store.config` / `store.prefix` and
     pass through `sanitize_uri()`.
   - `HTTPStore`: `sanitize_uri(store.url)`.
   - `MemoryStore`: `f"memory://id-{uuid4().hex}"` (generated once per
     `MemoryStore` instance via a weak-key cache rather than `id(store)` so
     CPython address reuse after garbage collection never collides across
     lifetimes).
3. **`str` or `pathlib.Path`**: Routed by scheme regex
   `r"^[A-Za-z][A-Za-z0-9+.-]*://"` (so Windows drive paths like `C:\repo`
   route as local paths):

| Input Pattern | Target `obstore` Constructor | Notes |
| --- | --- | --- |
| `Path` or string with no `://` (e.g. `./repo`, `~/data`, `/tmp/r`, `C:\r`) | `LocalStore(resolved_path, mkdir=True, automatic_cleanup=False)` | Expands `~` and `.resolve()`; raises `StorageConfigError` if `storage_options` non-empty |
| `file://...` | Parsed strictly, then `LocalStore(resolved_path, mkdir=True, automatic_cleanup=False)` | Rejects host other than `""` or `"localhost"`, query, fragment, NUL/controls (`InvalidPathError`); converts via `url2pathname` + `.resolve()`; rejects non-empty `storage_options` (`StorageConfigError`) |
| `memory://` or `memory:///...` | `MemoryStore()` | Isolated in-memory store (`root_uri = f"memory://id-{uuid4().hex}"`); rejects non-empty `storage_options` |
| `s3://`, `s3a://`, `gs://`, `az://`, `azure://`, `abfs://`, `abfss://` | `from_url(uri, **merged_options)` | Rejects embedded `userinfo` (`user:pass@`) or query/fragment in `uri` (`StorageConfigError`); applies default `client_options` timeouts |
| `http://`, `https://`, or any other scheme | Raises `StorageConfigError` | Excluded from default string routing (HLD Decision 7); callers needing read-only HTTP inject `obstore.store.HTTPStore` explicitly |

Notes on `LocalStore` flags:

- `automatic_cleanup=False` prevents concurrent `rmdir` vs `put` races on the
  bounded 256 two-hex `blobs/` shard directories.
- `mkdir=True` creates `<root>` if absent when opening a fresh local path and
  performs no write when `<root>` already exists (read-only existing roots work
  normally; unwritable parents fail with `StorageAuthError` / `StorageError`).

Notes on cloud `storage_options` and TLS safety:

- When `client_options` is not explicitly set (or omits timeouts),
  `resolve_backend()` supplies defaults `{"connect_timeout": "10s",
  "timeout": "60s"}`.
- Inspect `storage_options` and nested `client_options` for
  `allow_invalid_certificates=True` or `allow_http=True`: emit
  `logger.warning(...)` (logging only the flag name and sanitized `root_uri`,
  never secret values).
- `ObstoreBackend` **never retains `storage_options`** as an instance attribute.
  `ObstoreBackend.__repr__()` returns
  `f"ObstoreBackend(root_uri={self.root_uri!r})"`.

### URI & Error Scrubbing (`kirin.storage.sanitize`)

- `sanitize_uri(uri: str) -> str`: parses via `urllib.parse.urlsplit()`, strips
  `userinfo`, `query`, and `fragment`, and strips trailing `/` (preserving
  `file:///` and `memory://`).
- `scrub_error_text(text: str) -> str`: redacts URL query strings
  (`?[^ \t\r\n"'<>]+` -> `?<redacted>`), URL `userinfo` (`://[^/@\s]+@` ->
  `://<redacted>@`), `Authorization:` header values, `Bearer\s+\S+`, AWS
  access-key IDs (`AKIA[0-9A-Z]{16}`), and credential/signature key-value
  tokens (`sig=`, `Signature=`, `X-Amz-Signature=`, `X-Amz-Security-Token=`,
  `X-Goog-Signature=`, `X-Goog-Credential=`, `access_token=`, `api_key=`,
  `SecretAccessKey`, `secret_access_key`, `password=`, `token=`).
- Both `ObstoreBackend` operation wrappers AND `resolve_backend()` config error
  wrappers format translated messages using sanitized `root_uri` +
  `scrub_error_text(str(exc))` and raise **`from None`** so raw `obstore`
  exceptions carrying signed URLs or echoed config values never leak via
  `__cause__`.
- Construction around `from_url(uri, **merged_options)` never logs
  `storage_options`; production applications using `loguru` should configure
  sinks with `diagnose=False` so local variable frames are never dumped on
  uncaught errors.

### Symlink Containment for `LocalStore` (`LocalSymlinkGuard`)

Because `object_store`'s `LocalFileSystem` follows symlinks, `ObstoreBackend`
enforces containment on every `LocalStore` operation before delegating to
`obstore`:

1. Ensure `resolved_root` itself is a real directory
   (`Path(store.prefix).resolve()`).
2. For any key or prefix, walk each path component from `resolved_root`
   downward: if an existing component is a symlink (`os.path.islink`), raise
   `InvalidPathError`.
3. Verify the target path's resolved parent and final path satisfy
   `target.is_relative_to(resolved_root)` (else raise `InvalidPathError`).
4. During `list_prefix()` and `list_with_delimiter()` on `LocalStore`, verify
   returned entries do not traverse symlinks outside `resolved_root` (raising
   `InvalidPathError` if a symlink is present under `blobs/` or `datasets/`).

### `UpdateVersion` Construction for `obstore`

`obstore.put(..., mode=UpdateVersion)` raises `TypeError` if any `None` value
is present in the `mode` dict (verified against `obstore 0.12.1`).
`ObstoreBackend` builds the dict as:

```python
def to_obstore_update_mode(expected: ObjectVersion) -> dict[str, str]:
    mode: dict[str, str] = {}
    if expected.e_tag is not None:
        mode["e_tag"] = expected.e_tag
    if expected.version is not None:
        mode["version"] = expected.version
    if not mode:
        raise ValueError(
            "expected_version must contain at least one of e_tag or version"
        )
    return mode
```

Cloud `object_store` backends use the appropriate field(s) natively (`If-Match`
on S3/Azure, `ifGenerationMatch` on GCS; verified by integration tests on
versioned and unversioned buckets).

### Atomic CAS Strategy (`put_if_match`)

**Precondition checked at entry for ALL backends (before any lock or I/O)**:
If `expected_version.e_tag is None and expected_version.version is None`, raise
`ValueError` immediately.

1. **`MemoryStore`, `S3Store`, `GCSStore`, `AzureStore`**:
   - Call `obstore.put(store, key, data, mode=to_obstore_update_mode(expected_version))`
     and convert with `from_obstore_put_result(res)`.
   - Map `obstore.exceptions.PreconditionError` to `PreconditionFailedError`.
   - Inspect `obstore.exceptions.GenericError` for S3 HTTP `409 Conflict` /
     `ConditionalRequestConflict` (returned by AWS S3 on simultaneous
     conditional-put races) and map it to `PreconditionFailedError` (in
     `put_if_match`) or `ObjectAlreadyExistsError` (in `put_if_absent`).
2. **`LocalStore`** (`LocalCasLock` + digest verification):
   - Because `LocalFileSystem` supports atomic `PutMode::Create` natively but
     raises `NotImplementedError` on `PutMode::Update`, `ObstoreBackend`
     coordinates local mutable-key mutations inside
     `<resolved_root>/.kirin-locks/`:
     - Lock timeout: `LOCAL_LOCK_TIMEOUT_SECONDS: float = 30.0`.
     - Lock key normalization: map all `.kirin-probe/*` keys to the single
       fixed token `".kirin-probe"` (preventing per-probe lockfile inode
       leaks); for all other keys, use `key.casefold()` on case-insensitive
       platforms (`sys.platform in {"darwin", "win32"}`) so aliased spellings
       never split locks. Lock path:
       `<resolved_root>/.kirin-locks/<sha256(lock_token.encode("utf-8")).hexdigest()>.lock`.
     - Lock permissions (preventing `O_RDONLY` `flock(LOCK_EX)` local DoS):
       - Default single-owner mode: directory `0o700`, lock file `0o600`.
       - Group-shared mode: **only** when `<resolved_root>` itself is
         group-writable (`bool(os.stat(resolved_root).st_mode & 0o020)`), use
         directory `0o770` and lock file `0o660` (masked by process umask;
         **never** grant world `other` bits `o+rwx`).
       - Create `<resolved_root>/.kirin-locks` via
         `os.makedirs(locks_dir, mode=dir_mode, exist_ok=True)` and verify
         `locks_dir` is a real directory and not a symlink (else
         `InvalidPathError`).
     - Acquire an in-process `threading.Lock` keyed by `(resolved_root,
       lock_token)` (protected by an `os.register_at_fork(after_in_child=...)`
       hook on POSIX that re-initializes the lock registry in child processes
       so `fork()` cannot leave permanently locked entries).
     - Open the lock file safely and acquire an exclusive OS lock with bounded
       timeout:
       - POSIX: `os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
         file_mode)`, verify `stat.S_ISREG(os.fstat(fd).st_mode)` (else
         `InvalidPathError`), then loop
         `fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)` with short backoff
         until acquired or `LOCAL_LOCK_TIMEOUT_SECONDS` expires (mapping
         timeout to `StorageError`).
       - Windows: open without following reparse points, verify regular file,
         ensure 1 byte exists, `os.lseek(fd, 0, os.SEEK_SET)`, acquire
         exclusive byte-range lock on `[0, 1)` via Win32 `LockFileEx`
         (`LOCKFILE_EXCLUSIVE_LOCK | LOCKFILE_FAIL_IMMEDIATELY` retry loop) or
         `msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)` retry loop up to
         `LOCAL_LOCK_TIMEOUT_SECONDS` (mapping timeout to `StorageError`),
         seeking back to `0` before unlocking.
     - **Operations serialized under `LocalCasLock(key)` on `LocalStore`**:
       - `put_if_match(key, data, expected_version)` (always).
       - `put_if_absent(key, ...)` when `is_mutable_head_key(key)` is `True`.
       - `delete(key)` when `is_mutable_head_key(key)` is `True`.
       - `delete_many(keys)` for all keys where `is_mutable_head_key(key)` is
         `True`, acquired in **strictly sorted ascending key order**
         (`sorted(set(mutable_keys))`) and released in reverse order in
         `finally` (prevents multi-lock deadlocks).
     - **Inside `put_if_match` under `LocalCasLock`**:
       1. Run `LocalSymlinkGuard` on `key`.
       2. Call `obstore.head(store, key)`. If `FileNotFoundError`, raise
          `PreconditionFailedError`.
       3. Convert via `current_info = from_obstore_meta(raw_meta)`.
       4. If `expected_version.e_tag is not None` and
          `current_info.version.e_tag != expected_version.e_tag`, raise
          `PreconditionFailedError`.
       5. If `expected_version.version is not None`:
          - Bound check: if `is_mutable_head_key(key)`, read current bytes
            bounded by `HEAD_MAX_BYTES` (`65_536`), mapping
            `PayloadTooLargeError` to `CorruptManifestError`; for any other
            key, stream-hash without truncation.
          - Verify `sha256(current_bytes).hexdigest() == expected_version.version`;
            else raise `PreconditionFailedError`.
       6. Write via `res = obstore.put(store, key, data, mode="overwrite")`
          (atomic temp-file + `rename(2)`), and return
          `from_obstore_put_result(res, version_override=sha256(data).hexdigest())`.
     - Release OS lock, close fd, and release thread lock(s) in `finally`.
3. **Unsupported stores (e.g., injected `HTTPStore`)**:
   - `NotImplementedError` or `obstore.exceptions.NotSupportedError` maps to
     `StorageNotSupportedError`. Kirin fails loudly rather than silently
     downgrading to an unsafe overwrite.

### Backend CAS Diagnostic (`kirin.storage.diagnostics`)

```python
def verify_cas_support(backend: StorageBackend) -> None:
    """Verify backend enforces conditional writes and atomic abort semantics.

    Writes an ephemeral probe key under `.kirin-probe/<uuid4_hex>`, checks:
    1. put_if_absent creates key with payload b"kirin-cas-probe-v1" and
       rejects a second put_if_absent with ObjectAlreadyExistsError.
    2. put_if_match succeeds with a distinct payload b"kirin-cas-probe-v2"
       (ensuring content-MD5 ETag stores change ETag) using the current
       ObjectVersion and rejects a stale ObjectVersion with
       PreconditionFailedError.
    3. put_if_absent with an iterator that raises mid-stream aborts without
       creating a second probe key.

    Always deletes probe keys in a finally block.
    Raises StorageNotSupportedError if any check fails.
    """
```

### Streaming Transfers

- **Uploads (`put_if_absent`)**: Accepts `bytes` or `Iterable[bytes]`. Passed
  to `obstore.put(store, key, data, mode="create", chunk_size=chunk_size)`,
  streaming multipart uploads without buffering the whole payload in Python
  RAM. Verified on `obstore 0.12.1` (`MemoryStore` and `LocalStore`) to abort
  without creating `key` when the iterator raises mid-stream. For S3/cloud
  buckets, configure a bucket lifecycle rule to clean up incomplete multipart
  uploads after 1–7 days in case a writer process receives `SIGKILL` mid-upload.
- **Bounded small reads (`get_bytes`)**: Checks `raw_meta["size"] > max_bytes`
  first and also counts bytes while draining `result.stream()` so inaccurate
  backend size headers cannot bypass `max_bytes`; raises `PayloadTooLargeError`
  if exceeded.
- **Sequential streaming reads (`get_stream`)**: Calls `obstore.get(store,
  key)` and yields `bytes(chunk)` from `result.stream(min_chunk_size=chunk_size)`
  inside a context manager.
- **Random-access / file-like reads (`open_reader`)**: Wraps
  `obstore.open_reader(store, key, buffer_size=buffer_size, size=size)` in a
  context-managed `ObstoreStreamReader(io.RawIOBase)` (wrapped in
  `io.BufferedReader` so `io.TextIOWrapper` works seamlessly) implementing
  `read`, `readinto`, `readline`, `seek`, `tell`, `readable`, `seekable`,
  `writable` (returns `False`), `close`, `__enter__`, and `__exit__`. Converts
  `obstore.Bytes` to `bytes` and translates `obstore` exceptions during both
  open and read calls.

### Listing and Deletion Semantics

- **Segment-boundary listing**: `list_prefix(prefix)` and
  `list_with_delimiter(prefix)` validate `prefix` via
  `validate_storage_prefix(prefix)` and pass the normalized segment prefix (or
  `None` for `""`) to `obstore`. Both filter out any entry whose
  `first_segment.casefold() in {".kirin-locks", ".kirin-probe"}` and enforce
  whole path-segment boundary matching (`datasets/sales` matches only
  `datasets/sales/...`, never `datasets/sales_2025/...`).
- **Deletion**:
  - `delete(key, missing_ok=True)` catches `FileNotFoundError` when
    `missing_ok=True` and raises `ObjectNotFoundError` when `missing_ok=False`.
  - `delete_many(keys, missing_ok=True)` validates all keys upfront, returns on
    empty `keys`, acquires `LocalCasLock` in sorted key order on `LocalStore`
    for any mutable `head.json` keys, chunks bulk `obstore.delete()` calls to
    batches of `<= 1000` keys (matching S3 `DeleteObjects`), and on
    `FileNotFoundError` with `missing_ok=True` falls back to per-key deletes
    ignoring only `FileNotFoundError` (propagating auth/I/O errors
    immediately). With `missing_ok=False`, it first verifies every key via
    `obstore.head()` and raises `ObjectNotFoundError` naming the first missing
    key *before* any deletion, because bulk delete on S3 and `MemoryStore` is
    silent about absent keys (all-or-nothing semantics).

## Error Handling

Storage-layer exception hierarchy in `kirin.exceptions` (every class inherits
from `KirinError`; domain-level exceptions such as `ConcurrentCommitError`,
`CommitNotFoundError`, and `DetachedHeadError` are defined in the Commit Engine
LLD, where `CommitEngine` translates head-swap `PreconditionFailedError` into
`ConcurrentCommitError`):

| Source Condition / Exception | Kirin Exception | Parent Class(es) |
| --- | --- | --- |
| `builtins.FileNotFoundError` / `obstore.exceptions.NotFoundError` | `ObjectNotFoundError` | `StorageError`, `FileNotFoundError` |
| `obstore.exceptions.AlreadyExistsError` / S3 `409` on `put_if_absent` | `ObjectAlreadyExistsError` | `StorageError`, `FileExistsError` |
| `obstore.exceptions.PreconditionError` / S3 `409` on `put_if_match` / local ETag or digest mismatch | `PreconditionFailedError` | `StorageError` |
| `get_bytes(..., max_bytes=...)` or write-side manifest size limit exceeded | `PayloadTooLargeError` | `StorageError` |
| `obstore.exceptions.UnauthenticatedError` / `PermissionDeniedError` / local `PermissionError` | `StorageAuthError` | `StorageError` |
| `obstore.exceptions.UnknownConfigurationKeyError` / invalid `storage_options` / unsupported URI scheme / credentials in cloud URI | `StorageConfigError` | `StorageError`, `ValueError` |
| `obstore.exceptions.NotSupportedError` / `NotImplementedError` (non-`LocalStore`) / failed `verify_cas_support()` | `StorageNotSupportedError` | `StorageError` |
| Other `obstore.exceptions.BaseError` / `LocalCasLock` `OSError` or timeout | `StorageError` | `KirinError` |
| `obstore.exceptions.InvalidPathError` / invalid key, prefix, dataset name, logical path, symlink escape, `ELOOP`, invalid `file://` host/query | `InvalidPathError` | `KirinError`, `ValueError` |
| Valid JSON manifest with integer `format_version != 1` | `UnsupportedFormatError` | `KirinError` |
| Malformed JSON, BOM, duplicate keys, `NaN`/`Infinity`, non-finite floats, out-of-range ints, depth > 32, wrong field types, unknown keys, schema/invariant violations, `parent_hash` cycle | `CorruptManifestError` | `KirinError` |
| Commit JCS SHA-256 mismatch, filename-stem hash mismatch, blob SHA-256/size mismatch on read/cache, Pass-2 source mutation during upload | `IntegrityError` | `KirinError` |

All translated `StorageError` messages embed sanitized `root_uri`, `key` (when
applicable), and `scrub_error_text(str(exc))` and suppress raw `__cause__`
(`from None`) so signed URLs or tokens cannot leak.

## Edge Cases

- **Concurrent local writers (threads or processes)**: `LocalCasLock` in
  `<root>/.kirin-locks/` plus content-digest verification serialize all
  mutations to `head.json`; the second writer receives
  `PreconditionFailedError`. Works across containers and differing `$TMPDIR`
  values sharing the same local repository mount.
- **Shared multi-user local repositories**: `.kirin-locks/` defaults to `0o700`
  (lock files `0o600`), making local repositories single-user by default so
  other local users cannot hold `O_RDONLY` `flock(LOCK_EX)` locks. When
  `<root>` is explicitly configured as group-writable (mode bit `0o020`),
  `.kirin-locks/` widens to `0o770`/`0o660` (never world-readable/writable) for
  a dedicated writer group. Multi-host or multi-tenant shared repositories must
  use a native object store (S3, GCS, Azure, MinIO, R2) because advisory OS
  locks do not span NFS/SMB hosts.
- **Process `fork()` safety**: `os.register_at_fork(after_in_child=...)` clears
  the in-process lock registry after `fork()` on POSIX so child processes never
  inherit deadlocked `threading.Lock` instances.
- **Lock file lifecycle**: Lock files in `<root>/.kirin-locks/` are zero-byte
  (1-byte on Windows) coordination files that are never unlinked while active
  (unlinking an `flock`'d file breaks mutual exclusion for subsequent openers).
- **Residual `head.json` rollback risk**: Commit manifests are hash-verified
  and `dataset_name`-bound (forged commits are rejected), but `head.json` is
  not externally signed or anchored; an attacker with direct bucket write
  access could roll `head.json` back to an earlier valid commit. External
  signing/anchoring is out of scope for v1.
- **Empty files (0 bytes)**: `put_if_absent` stores a 0-byte blob under SHA-256
  `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`;
  `get_stream` yields zero chunks cleanly.
- **Root listing (`prefix=""`)**: Maps to `None` in `obstore.list` /
  `list_with_delimiter` and excludes `.kirin-locks` and `.kirin-probe`.
- **Trailing slashes on root URIs**: Normalized by `sanitize_uri()` so
  `s3://bucket/prefix/` and `s3://bucket/prefix` share one canonical `root_uri`.
- **S3-compatible servers that silently ignore `If-Match`**: Cannot be detected
  by HTTP error codes alone; callers targeting third-party S3-compatible
  endpoints should run `verify_cas_support(backend)` before production use.

## Dependencies

- **`obstore`**: Rust-backed object storage I/O (local, memory, S3, GCS,
  Azure, injected HTTP) — imported only by `kirin.storage.obstore_backend`.
- **`loguru`**: Structured logging (logs sanitized `root_uri` and keys only;
  never logs `storage_options` or raw credentials).
- **Python standard library**: `contextlib`, `ctypes` (Windows lock),
  `dataclasses`, `datetime`, `fcntl` / `msvcrt`, `hashlib`, `io`, `json`,
  `math`, `os`, `pathlib`, `re`, `stat`, `sys`, `threading`, `time`, `types`,
  `typing`, `unicodedata`, `urllib.parse`, `urllib.request`, `uuid`, `weakref`.

## Related Documents

- [High-Level Design](../../high-level-design.md)
- [Backend Operations EARS](./backend-operations-EARS.md)
- [Conditional Writes EARS](./conditional-writes-EARS.md)
- [Storage Format EARS](./storage-format-EARS.md)
