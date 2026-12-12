# Blob Store - EARS

**Parent LLD**: ./LLD.md

## Construction, Logging & Trust Boundaries

- [ ] **ENG-BLOB-001**: When `BlobStore` is constructed, the system shall
  validate `type(chunk_size) is int and 1 <= chunk_size <= MAX_CHUNK_SIZE`
  (raising `ValueError` otherwise) and expose `chunk_size` as a read-only
  property.
- [ ] **ENG-BLOB-002**: The system shall expose blob bytes to callers via
  `read_verified_bytes` and `download_verified` only after full EOF SHA-256 and
  byte-length verification completes, treating `iter_verified_chunks` output as
  unverified until iteration finishes without `IntegrityError`.
- [ ] **ENG-BLOB-003**: The system shall never include credential values, query
  tokens, or raw file contents in any `loguru` message or exception string
  emitted by `kirin.engine`.

## Upload & Pass-2 Verification (`BlobStore.put_blob`)

- [ ] **ENG-BLOB-010**: If `BlobStore.put_blob` receives a `source` that is not
  a `Path`, `bytes`, or readable binary stream (including `str` or
  `io.TextIOBase`), or receives `str` chunks from a custom stream, then the
  system shall raise `TypeError`.
- [ ] **ENG-BLOB-011**: If `BlobStore.put_blob` receives `max_spool_bytes` that
  is not `None` and not `type(v) is int and v >= 1`, then the system shall
  raise `ValueError`.
- [ ] **ENG-BLOB-012**: When `BlobStore.put_blob` uploads `bytes` that are
  absent from `backend`, the system shall call `backend.put_if_absent` at
  `blob_key(hash)` and return `BlobRef(hash, size, deduplicated=False)`.
- [ ] **ENG-BLOB-013**: When `BlobStore.put_blob` finds an existing object at
  `blob_key(expected_hash)` via `backend.head` with `info.size ==
  expected_size`, the system shall skip uploading and return
  `BlobRef(expected_hash, expected_size, deduplicated=True)`.
- [ ] **ENG-BLOB-014**: If an existing object at `blob_key(expected_hash)`
  found via `backend.head` (before upload or after `ObjectAlreadyExistsError`)
  has `info.size != expected_size`, then the system shall raise
  `IntegrityError`.
- [ ] **ENG-BLOB-015**: When `BlobStore.put_blob` opens a `Path` on POSIX, the
  system shall call `os.open(source, O_RDONLY | O_NONBLOCK | O_CLOEXEC)`
  (translating `IsADirectoryError`, `ENXIO`, and `EOPNOTSUPP` to
  `InvalidPathError` while preserving `FileNotFoundError` and
  `PermissionError`), immediately wrap the descriptor in
  `with os.fdopen(raw_fd, "rb") as fh`, verify `stat.S_ISREG` (raising
  `InvalidPathError` on directories, FIFOs, sockets, or devices without
  blocking), clear `O_NONBLOCK`, and close `fh` via the `with` block on return
  or exception.
- [ ] **ENG-BLOB-016**: When `BlobStore.put_blob` opens a `Path` on Windows,
  the system shall verify `stat.S_ISREG` before opening and again via
  `os.fstat(fh.fileno())` inside `with open(source, "rb") as fh`, raising
  `InvalidPathError` for non-regular files.
- [ ] **ENG-BLOB-017**: When `BlobStore.put_blob` uploads an absent `Path` or
  seekable `BinaryIO`, the system shall hash in Pass 1 from offset `0` (for
  `Path`) or recorded `start_pos = source.tell()` (for seekable `BinaryIO`),
  seek back to that starting offset for Pass 2, stream through a verifying
  generator to `backend.put_if_absent`, and return
  `BlobRef(expected_hash, expected_size, deduplicated=False)`.
- [ ] **ENG-BLOB-018**: If a source file or stream grows
  (`pass2_bytes > expected_size`), truncates, or mutates
  (`pass2_hash != expected_hash`) between Pass 1 and Pass 2 of
  `BlobStore.put_blob`, then the verifying generator shall raise
  `IntegrityError` before yielding `StopIteration`, causing `put_if_absent` to
  abort without creating the blob.
- [ ] **ENG-BLOB-019**: If a concurrent uploader wins `put_if_absent` during
  `BlobStore.put_blob` (`ObjectAlreadyExistsError`), then the system shall
  verify `backend.head(blob_key(expected_hash)).size == expected_size` and
  return `BlobRef(expected_hash, expected_size, deduplicated=True)`.
- [ ] **ENG-BLOB-020**: When `BlobStore.put_blob` receives a non-seekable
  `BinaryIO`, the system shall spool into a private `0o600`
  `tempfile.TemporaryFile()` while computing Pass-1 SHA-256 and length, upload
  from the open spool fd with dedup and Pass-2 verification, and close the
  spool in `finally`.
- [ ] **ENG-BLOB-021**: If a non-seekable `BinaryIO` passed to
  `BlobStore.put_blob` exceeds `max_spool_bytes`, then the system shall close
  the temporary spool file and raise `PayloadTooLargeError`.

## Verified Reads, Downloads & Opt-In Unverified Reader

- [ ] **ENG-BLOB-030**: When any `BlobStore` read or download method is called,
  the system shall validate `expected_hash` via `validate_sha256` and
  `type(expected_size) is int and expected_size >= 0` (`ValueError` otherwise).
- [ ] **ENG-BLOB-031**: When `BlobStore.iter_verified_chunks` streams a blob
  from `backend.get_stream`, the system shall update running SHA-256 and byte
  count across arbitrary chunk sizes and yield chunks until EOF.
- [ ] **ENG-BLOB-032**: If `BlobStore.iter_verified_chunks` reads more than
  `expected_size` bytes or finds `bytes_read != expected_size` or
  `digest != expected_hash` at EOF, then the system shall raise
  `IntegrityError`.
- [ ] **ENG-BLOB-033**: If `BlobStore.read_verified_bytes` receives
  `max_bytes` that is not `None` and not `type(v) is int and v >= 1`, then the
  system shall raise `ValueError`.
- [ ] **ENG-BLOB-034**: If `BlobStore.read_verified_bytes` is called with
  `max_bytes is not None` and `expected_size > max_bytes`, then the system
  shall raise `PayloadTooLargeError` before reading from `backend`.
- [ ] **ENG-BLOB-035**: When `BlobStore.read_verified_bytes` reads a valid
  blob within `max_bytes`, the system shall buffer chunks from
  `iter_verified_chunks` and return `bytes` only after EOF verification passes.
- [ ] **ENG-BLOB-036**: If `BlobStore.download_verified` targets a `dest_path`
  where `os.path.islink(dest_path)` is `True` or any newly created parent
  directory component is a symlink, then the system shall raise
  `InvalidPathError`.
- [ ] **ENG-BLOB-037**: If `BlobStore.download_verified` is called with
  `overwrite=False` and `os.path.lexists(dest_path)` is `True`, then the system
  shall raise `FileExistsError` before staging bytes.
- [ ] **ENG-BLOB-038**: When `BlobStore.download_verified` writes a valid blob
  to `dest_path`, the system shall stream via `iter_verified_chunks` into a
  sibling `0o600` temp file, publish atomically (`os.replace` for
  `overwrite=True`; POSIX `os.link`+`os.unlink` or Windows `os.rename` for
  `overwrite=False`), unlink the temp file in `finally` on any error, and
  return `dest_path`.
- [ ] **ENG-BLOB-039**: When `BlobStore.open_unverified_reader` is called, the
  system shall delegate to `backend.open_reader(blob_key(expected_hash),
  buffer_size=buffer_size, size=expected_size)` as explicit opt-in unverified
  range reading.

## Related Documents

- [Commit Engine & Concurrency LLD](./LLD.md)
- [High-Level Design](../../high-level-design.md)
