# Conditional Writes - EARS

**Parent LLD**: ./LLD.md

## Create-If-Absent (`put_if_absent`)

- [ ] **STOR-CAS-001**: If `put_if_absent` is called with `chunk_size` outside
  `[1, MAX_CHUNK_SIZE]`, then the system shall raise `ValueError`.
- [ ] **STOR-CAS-002**: When `put_if_absent` is called for an absent key with
  `bytes` or an `Iterable[bytes]`, the system shall consume `Iterable[bytes]`
  incrementally without buffering the whole payload in Python memory,
  atomically create the object, and return an `ObjectVersion`.
- [ ] **STOR-CAS-003**: If `put_if_absent` is called for a key that already
  exists (including S3 HTTP `409` conflict on create), then the system shall
  raise `ObjectAlreadyExistsError` without overwriting the existing object.
- [ ] **STOR-CAS-004**: If an `Iterable[bytes]` passed to `put_if_absent`
  raises any exception before exhaustion, then the system shall abort the
  upload without creating or publishing the target key and propagate the
  exception.
- [ ] **STOR-CAS-005**: When `put_if_absent` is called with `b""` or an empty
  iterator, the system shall store a 0-byte object atomically and return its
  `ObjectVersion`.

## Compare-and-Swap Updates (`put_if_match`)

- [ ] **STOR-CAS-010**: If `put_if_match` is called with an `ObjectVersion`
  where both `e_tag` and `version` are `None`, then the system shall raise
  `ValueError` before acquiring any lock or performing storage I/O on all
  backends.
- [ ] **STOR-CAS-011**: When `put_if_match` is called on `MemoryStore`,
  `S3Store`, `GCSStore`, or `AzureStore`, the system shall pass only non-`None`
  `e_tag` and `version` keys in `obstore`'s `UpdateVersion` dictionary and
  return the updated `ObjectVersion`.
- [ ] **STOR-CAS-012**: If `put_if_match` targets a missing key or encounters a
  version mismatch (including `obstore.exceptions.PreconditionError` or S3 HTTP
  `409` `ConditionalRequestConflict`), then the system shall raise
  `PreconditionFailedError` without modifying the stored object.
- [ ] **STOR-CAS-013**: If `put_if_match` is invoked on a non-`LocalStore`
  backend that raises `NotImplementedError` or `NotSupportedError` (such as an
  injected `HTTPStore`), then the system shall raise
  `StorageNotSupportedError`.

## Local Filesystem CAS Emulation (`LocalCasLock`)

- [ ] **STOR-CAS-020**: Where `ObstoreBackend` wraps a `LocalStore`, `get_bytes`,
  `put_if_absent` with `bytes`, and `put_if_match` shall populate
  `ObjectVersion.version` with `sha256(data).hexdigest()`.
- [ ] **STOR-CAS-021**: Where `ObstoreBackend` wraps a `LocalStore`, `head`,
  `list_prefix`, `list_with_delimiter`, and `put_if_absent` with
  `Iterable[bytes]` shall populate `ObjectVersion.version` as `None`.
- [ ] **STOR-CAS-022**: Where `ObstoreBackend` wraps a `LocalStore`, the system
  shall serialize `put_if_match`, mutable `head.json` `put_if_absent`, mutable
  `head.json` `delete`, and mutable `head.json` keys in `delete_many` under
  `LocalCasLock` stored at `<resolved_root>/.kirin-locks/<sha256(token)>.lock`.
- [ ] **STOR-CAS-023**: Where `ObstoreBackend` wraps a `LocalStore`,
  `LocalCasLock` shall map all `.kirin-probe/*` keys to the single lock token
  `".kirin-probe"` and case-fold all other lock tokens on `darwin` and `win32`.
- [ ] **STOR-CAS-024**: Where `ObstoreBackend` wraps a `LocalStore`, the system
  shall never unlink active lock files under `<resolved_root>/.kirin-locks/`.
- [ ] **STOR-CAS-025**: Where `ObstoreBackend` wraps a `LocalStore` on POSIX,
  `LocalCasLock` shall create `.kirin-locks/` with mode `0o700` and lock files
  with mode `0o600` by default, widen only to `0o770` and `0o660` (masked by
  umask, never granting `other` bits) when `<resolved_root>` has group-write
  bit `0o020` set, and verify `.kirin-locks/` is a real directory and not a
  symlink (raising `InvalidPathError` on violation).
- [ ] **STOR-CAS-026**: Where `ObstoreBackend` wraps a `LocalStore` on POSIX,
  `LocalCasLock` shall open lock files with `O_CREAT | O_RDWR | O_NOFOLLOW`,
  verify `stat.S_ISREG` (raising `InvalidPathError` on symlinks or special
  files), and retry `fcntl.flock(fd, LOCK_EX | LOCK_NB)` up to
  `LOCAL_LOCK_TIMEOUT_SECONDS = 30.0`, raising `StorageError` on timeout.
- [ ] **STOR-CAS-027**: Where `ObstoreBackend` wraps a `LocalStore` on Windows,
  `LocalCasLock` shall verify `.kirin-locks/` is a real directory and not a
  symlink or junction (`InvalidPathError`), open lock files without following
  reparse points, verify a regular file (`InvalidPathError`), seek to byte
  offset `0` before locking and unlocking, acquire an exclusive lock on byte
  range `[0, 1)` up to `30.0` seconds, and raise `StorageError` on timeout.
- [ ] **STOR-CAS-028**: Where `ObstoreBackend` wraps a `LocalStore`,
  `delete_many` shall acquire `LocalCasLock` for all mutable `head.json` keys
  in strictly sorted ascending order and release all acquired locks in reverse
  order in `finally`.
- [ ] **STOR-CAS-029**: Where `ObstoreBackend` wraps a `LocalStore` on POSIX,
  the system shall register an `os.register_at_fork(after_in_child=...)` hook
  that clears and re-initializes the in-process lock registry in child
  processes.
- [ ] **STOR-CAS-030**: When `LocalStore` executes `put_if_match` under
  `LocalCasLock`, the system shall run `LocalSymlinkGuard`, verify the key
  exists (`PreconditionFailedError` if absent), verify `e_tag` when
  `expected_version.e_tag` is set, verify SHA-256 of current bytes (bounded by
  `HEAD_MAX_BYTES` for mutable head keys, mapping `PayloadTooLargeError` to
  `CorruptManifestError`) when `expected_version.version` is set, and write via
  atomic rename on match.

## Backend CAS Diagnostic (`verify_cas_support`)

- [ ] **STOR-CAS-040**: When `verify_cas_support(backend)` runs Check 1, the
  system shall create an ephemeral probe key under `.kirin-probe/<uuid4_hex>`
  with `b"kirin-cas-probe-v1"` via `put_if_absent` and assert that a second
  `put_if_absent` on that key raises `ObjectAlreadyExistsError`.
- [ ] **STOR-CAS-041**: When `verify_cas_support(backend)` runs Check 2, the
  system shall update the probe key via `put_if_match` with distinct payload
  `b"kirin-cas-probe-v2"` using its current `ObjectVersion` and assert that
  reusing the stale `ObjectVersion` raises `PreconditionFailedError`.
- [ ] **STOR-CAS-042**: When `verify_cas_support(backend)` runs Check 3, the
  system shall call `put_if_absent` on a second `.kirin-probe/<uuid4_hex>` key
  with an iterator that raises mid-stream and assert that the key does not
  exist afterward.
- [ ] **STOR-CAS-043**: If any check inside `verify_cas_support(backend)` fails
  to enforce conditional or abort semantics, then the system shall raise
  `StorageNotSupportedError`.
- [ ] **STOR-CAS-044**: The system shall delete every probe key created by
  `verify_cas_support` inside a `finally` block on both passing and failing
  runs.

## Related Documents

- [Storage Backend & On-Disk Format LLD](./LLD.md)
- [High-Level Design](../../high-level-design.md)
