# Storage Format - EARS

**Parent LLD**: ./LLD.md

## Layout Keys & Validators

- [x] **STOR-FMT-001**: If any non-`str` value is passed to
  `validate_storage_key`, `validate_storage_prefix`, `validate_dataset_name`,
  `normalize_logical_path`, or `validate_sha256`, then the system shall raise
  `TypeError`.
- [x] **STOR-FMT-002**: If any string passed to `validate_storage_key` or
  `normalize_logical_path` fails strict UTF-8 encoding or contains any
  character whose Unicode general category is in `{"Cc", "Cf", "Cs"}` (such as
  `0x00`–`0x1F`, `0x7F`, `0x80`–`0x9F`, bidirectional overrides, BOM `U+FEFF`,
  or lone surrogates), then the system shall raise `InvalidPathError`.
- [x] **STOR-FMT-003**: When `validate_storage_key` is called, the system shall
  reject empty strings, leading or trailing `/`, `//`, `\`, `.` or `..`
  segments, any key whose first segment after `rstrip(". ").casefold()` equals
  `".kirin-locks"`, any `.kirin-probe` key not matching
  `\.kirin-probe/[0-9a-f]{32}`, and any 3-segment `datasets/*/head.json`
  case or trailing-dot/space alias that is not exact lowercase
  `datasets/<valid_dataset_name>/head.json`, raising `InvalidPathError`.
- [x] **STOR-FMT-004**: When `validate_storage_prefix` is called, the system
  shall return `None` for `""`, strip at most one trailing `/` for non-empty
  input, validate the result via `validate_storage_key`, and reject any prefix
  whose first segment after `rstrip(". ").casefold()` is in
  `{".kirin-locks", ".kirin-probe"}` with `InvalidPathError`.
- [x] **STOR-FMT-005**: When `validate_dataset_name` is called, the system
  shall accept only strings matching `re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,127}",
  name)` that do not end with `.` and whose base stem before the first `.` is
  not a Windows reserved device name (`con`, `prn`, `aux`, `nul`,
  `com0`–`com9`, `lpt0`–`lpt9`), raising `InvalidPathError` otherwise.
- [x] **STOR-FMT-006**: When `normalize_logical_path` is called, the system
  shall normalize to Unicode NFC, enforce total UTF-8 length `<= 1024` bytes
  and per-segment UTF-8 length `<= 255` bytes, reject `\`, leading/trailing
  `/`, `//`, `.`, `..`, `< > : " | ? *`, trailing `.` or ASCII space per
  segment, and Windows reserved device stems per segment, raising
  `InvalidPathError` on violation.
- [x] **STOR-FMT-007**: When `validate_sha256` is called, the system shall
  accept only strings matching `re.fullmatch(r"[0-9a-f]{64}", digest)` and
  raise `InvalidPathError` otherwise.
- [x] **STOR-FMT-008**: When layout key helpers are called, the system shall
  validate inputs before formatting and return `"blobs"` for `blobs_prefix()`,
  `"datasets"` for `datasets_prefix()`, `"blobs/{h[:2]}/{h[2:]}"` for
  `blob_key(h)`, `"datasets/{name}"` for `dataset_prefix(name)`,
  `"datasets/{name}/head.json"` for `head_key(name)`,
  `"datasets/{name}/commits"` for `commits_prefix(name)`,
  `"datasets/{name}/commits/{h}.json"` for `commit_key(name, h)`, and
  `".kirin-probe/{token}"` for `probe_key(token)`.
- [x] **STOR-FMT-009**: When `is_mutable_head_key(key)` is called, the system
  shall return `True` if and only if `key` matches exact
  `datasets/<valid_dataset_name>/head.json` and `False` otherwise.

## Strict JSON, Timestamps & RFC 8785 (JCS) Canonical Hashing

- [x] **STOR-FMT-010**: When `parse_strict_json` parses manifest bytes, the
  system shall reject UTF-8 BOM, invalid UTF-8, `NaN`, `Infinity`, `-Infinity`,
  overflow floats such as `1e400`, integers outside `[-(2**53 - 1),
  2**53 - 1]`, duplicate JSON object keys, non-dict root values, and container
  nesting depth `> max_depth` (root = `1`, default `max_depth = 32`), raising
  `CorruptManifestError`.
- [x] **STOR-FMT-011**: If a parsed manifest's `format_version` is missing or
  fails `type(v) is int` (including `True`, `False`, or `1.0`), then the system
  shall raise `CorruptManifestError`.
- [x] **STOR-FMT-012**: If a parsed manifest's `format_version` is an integer
  other than `1`, then the system shall raise `UnsupportedFormatError`.
- [x] **STOR-FMT-013**: When `format_utc_timestamp` formats a `datetime`, the
  system shall emit exact 27-character UTC microsecond ISO-8601 format
  `YYYY-MM-DDTHH:MM:SS.ffffffZ`.
- [x] **STOR-FMT-014**: If `parse_utc_timestamp` receives a non-string, a
  timestamp not ending with `"Z"` (including naive timestamps or `+00:00`
  offsets), an unparseable timestamp, or a leap second (`second == 60`), then
  the system shall raise `CorruptManifestError`.
- [x] **STOR-FMT-015**: When `dumps_jcs` serializes a JSON value, the system
  shall emit RFC 8785 (JCS) UTF-8 bytes with UTF-16 code-unit key sorting,
  `-0.0` normalized to `0`, ES6 number formatting, minimal string escaping, and
  no extraneous whitespace, raising `ValueError` on unsupported types,
  non-finite numbers, integers outside `[-(2**53 - 1), 2**53 - 1]`, or
  container depth `> max_depth`.
- [x] **STOR-FMT-016**: When `compute_commit_hash` hashes a commit payload
  excluding `"hash"` (and including `"dataset_name"`), the system shall return
  the 64-character lowercase hex SHA-256 of `dumps_jcs(payload_without_hash)`.
- [x] **STOR-FMT-017**: When `freeze_json_value` freezes parsed or constructed
  metadata, the system shall recursively convert `dict` values to
  `MappingProxyType` and `list` values to `tuple`.

## Manifest Schemas (`head.json` & `commits/<hash>.json`)

- [x] **STOR-FMT-020**: When `parse_head_manifest(raw, dataset_name=...)` runs,
  the system shall enforce `format_version == 1`, exact `dataset_name` match,
  unknown-key rejection, strict UTF-8 `description` with no `{"Cc", "Cf",
  "Cs"}` characters except `\n` and `\t`, `(head is None) == (commit_count ==
  0)` with `type(commit_count) is int and commit_count >= 0`, validated SHA-256
  `head` when non-null, and `parse_utc_timestamp(updated_at)`, raising
  `UnsupportedFormatError` or `CorruptManifestError` on violation.
- [x] **STOR-FMT-021**: When `serialize_head_manifest` encodes a
  `HeadManifest`, the system shall validate all fields (`ValueError` on invalid
  field values) and raise `PayloadTooLargeError` if the encoded UTF-8 bytes
  exceed `HEAD_MAX_BYTES` (`65_536`).
- [x] **STOR-FMT-022**: When `parse_commit_manifest(raw, dataset_name=...,
  expected_hash=...)` validates commit-level fields, the system shall enforce
  `format_version == 1`, unknown top-level key rejection, exact `dataset_name`
  match, `hash` matching `[0-9a-f]{64}`, `parent_hash` equal to `None` or a
  64-char hex digest `!= hash`, non-empty non-whitespace `message`
  (`<= MESSAGE_MAX_BYTES` UTF-8 bytes, no `{"Cc", "Cf", "Cs"}` except
  `\n`/`\t`), `parse_utc_timestamp(timestamp)`, unique non-empty control-free
  `tags`, `type(metadata) is dict` within document depth `<= 32`,
  already-normalized `files` keys, case-folded NFC uniqueness, and case-folded
  segment-prefix separation, raising `UnsupportedFormatError` or
  `CorruptManifestError` on violation.
- [x] **STOR-FMT-023**: When `parse_commit_manifest` validates each `FileEntry`
  under `files`, the system shall reject unknown `FileEntry` keys, require
  `hash` matching `[0-9a-f]{64}`, require `type(size) is int and size >= 0`,
  require `content_type` to be `None` or ASCII `<= CONTENT_TYPE_MAX_LEN` (255)
  matching `type/subtype` token syntax before optional `;` parameters with no
  control/CR/LF/bidi characters, and require `type(metadata) is dict` within
  document depth `<= 32`, raising `CorruptManifestError` on violation.
- [x] **STOR-FMT-024**: If `parse_commit_manifest` finds `commit["hash"] !=
  expected_hash` or `compute_commit_hash(payload_without_hash) !=
  commit["hash"]`, then the system shall raise `IntegrityError`; otherwise the
  system shall return a deeply frozen `CommitManifest`.
- [x] **STOR-FMT-025**: When `serialize_commit_manifest(manifest,
  max_bytes=COMMIT_MAX_BYTES)` encodes a `CommitManifest`, the system shall
  validate all schema invariants and `max_depth <= 32` via `dumps_jcs`
  (`ValueError` on invalid values) and raise `PayloadTooLargeError` if the
  encoded bytes exceed `max_bytes`.

## Related Documents

- [Storage Backend & On-Disk Format LLD](./LLD.md)
- [High-Level Design](../../high-level-design.md)
