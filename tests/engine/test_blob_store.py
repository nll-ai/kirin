"""Tests for BlobStore upload, Pass-2 TOCTOU verification, reads, and downloads."""

import hashlib
import io
import os

import pytest

from kirin.engine.blobs import BlobStore
from kirin.exceptions import (
    IntegrityError,
    InvalidPathError,
    PayloadTooLargeError,
)
from kirin.storage.layout import blob_key
from kirin.storage.obstore_backend import resolve_backend


# @spec ENG-BLOB-001, ENG-BLOB-010, ENG-BLOB-011
def test_blob_store_validation_and_source_types(tmp_path):
    """BlobStore validates chunk_size, max_spool_bytes, and source types."""
    backend = resolve_backend("memory://")
    with pytest.raises(ValueError):
        BlobStore(backend, chunk_size=0)
    with pytest.raises(ValueError):
        BlobStore(backend, chunk_size=True)  # type: ignore[arg-type]

    store = BlobStore(backend, chunk_size=1024)
    assert store.chunk_size == 1024

    with pytest.raises(ValueError):
        store.put_blob(b"abc", max_spool_bytes=0)
    with pytest.raises(TypeError):
        store.put_blob("not-a-path")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        store.put_blob(io.StringIO("text stream"))  # type: ignore[arg-type]

    # Custom stream yielding str fails with TypeError
    class BadStream:
        def seekable(self) -> bool:
            return False

        def read(self, n: int = -1) -> str:
            return "not-bytes"

    with pytest.raises(TypeError):
        store.put_blob(BadStream())  # type: ignore[arg-type]


# @spec ENG-BLOB-012, ENG-BLOB-013, ENG-BLOB-014, ENG-BLOB-019
def test_put_blob_bytes_dedup_and_size_mismatch():
    """put_blob deduplicates bytes and raises IntegrityError on remote size mismatch."""
    backend = resolve_backend("memory://")
    store = BlobStore(backend, chunk_size=8)

    data = b"hello world from kirin"
    expected_hash = hashlib.sha256(data).hexdigest()

    ref1 = store.put_blob(data)
    assert ref1.hash == expected_hash
    assert ref1.size == len(data)
    assert ref1.deduplicated is False

    ref2 = store.put_blob(data)
    assert ref2.hash == expected_hash
    assert ref2.deduplicated is True

    # Plant corrupted remote blob with mismatched size under another hash
    other = b"some other payload"
    other_hash = hashlib.sha256(other).hexdigest()
    backend.put_if_absent(blob_key(other_hash), b"short")
    with pytest.raises(IntegrityError):
        store.put_blob(other)


# @spec ENG-BLOB-015, ENG-BLOB-016, ENG-BLOB-017, ENG-BLOB-018
def test_put_blob_path_fifo_rejection_and_pass2_toctou(tmp_path):
    """put_blob rejects directories/FIFOs without blocking and aborts on Pass-2 drift."""
    backend = resolve_backend(tmp_path / "repo")
    store = BlobStore(backend, chunk_size=4)

    # Directory -> InvalidPathError
    d = tmp_path / "a_dir"
    d.mkdir()
    with pytest.raises(InvalidPathError):
        store.put_blob(d)

    # FIFO -> InvalidPathError without blocking (POSIX)
    if hasattr(os, "mkfifo"):
        fifo = tmp_path / "pipe.fifo"
        os.mkfifo(fifo)
        with pytest.raises(InvalidPathError):
            store.put_blob(fifo)

    # Regular file upload + dedup
    src = tmp_path / "sample.bin"
    src.write_bytes(b"abcdefghij")
    ref = store.put_blob(src)
    assert ref.size == 10
    assert ref.deduplicated is False

    # Seekable BinaryIO starting mid-stream seeks back to start_pos
    buf = io.BytesIO(b"PREFIX_BODY_CONTENT")
    buf.seek(7)
    ref_seek = store.put_blob(buf)
    assert ref_seek.hash == hashlib.sha256(b"BODY_CONTENT").hexdigest()
    assert ref_seek.size == len(b"BODY_CONTENT")

    # Mutating seekable stream between Pass 1 and Pass 2 -> IntegrityError + no blob
    class MutatingStream(io.BytesIO):
        def __init__(self) -> None:
            super().__init__(b"version-1")
            self.seeks = 0

        def seek(self, pos: int, whence: int = 0) -> int:
            self.seeks += 1
            if self.seeks == 1:
                super().seek(0)
                self.truncate(0)
                self.write(b"version-2")
            return super().seek(pos, whence)

    mut = MutatingStream()
    h1 = hashlib.sha256(b"version-1").hexdigest()
    with pytest.raises(IntegrityError):
        store.put_blob(mut)
    assert backend.exists(blob_key(h1)) is False


# @spec ENG-BLOB-020, ENG-BLOB-021
def test_put_blob_non_seekable_spool_and_cap():
    """Non-seekable streams spool privately and enforce max_spool_bytes."""
    backend = resolve_backend("memory://")
    store = BlobStore(backend, chunk_size=4)

    class NonSeekable:
        def __init__(self, payload: bytes) -> None:
            self.inner = io.BytesIO(payload)

        def seekable(self) -> bool:
            return False

        def read(self, n: int = -1) -> bytes:
            return self.inner.read(n)

    ref = store.put_blob(NonSeekable(b"streamed-payload"))  # type: ignore[arg-type]
    assert ref.hash == hashlib.sha256(b"streamed-payload").hexdigest()
    assert ref.deduplicated is False

    with pytest.raises(PayloadTooLargeError):
        store.put_blob(
            NonSeekable(b"0123456789"),  # type: ignore[arg-type]
            max_spool_bytes=5,
        )


# @spec ENG-BLOB-002, ENG-BLOB-030, ENG-BLOB-031, ENG-BLOB-032, ENG-BLOB-033,
#       ENG-BLOB-034, ENG-BLOB-035, ENG-BLOB-036, ENG-BLOB-037, ENG-BLOB-038,
#       ENG-BLOB-039
def test_verified_reads_downloads_and_unverified_reader(tmp_path):
    """BlobStore verifies SHA-256/size on reads and downloads and blocks symlinks."""
    backend = resolve_backend(tmp_path / "repo")
    store = BlobStore(backend, chunk_size=4)

    payload = b"verified blob content 12345"
    ref = store.put_blob(payload)

    assert store.read_verified_bytes(ref.hash, ref.size) == payload
    with pytest.raises(PayloadTooLargeError):
        store.read_verified_bytes(ref.hash, ref.size, max_bytes=4)
    with pytest.raises(ValueError):
        store.read_verified_bytes(ref.hash, ref.size, max_bytes=0)

    # Corrupt blob on disk (same size) -> IntegrityError on read and download
    bad_hash = hashlib.sha256(b"expected-data").hexdigest()
    backend.put_if_absent(blob_key(bad_hash), b"tampered-data")
    with pytest.raises(IntegrityError):
        store.read_verified_bytes(bad_hash, len(b"expected-data"))

    bad_dest = tmp_path / "bad.bin"
    with pytest.raises(IntegrityError):
        store.download_verified(bad_hash, len(b"expected-data"), bad_dest)
    assert not bad_dest.exists()

    # Valid download + overwrite=False no-clobber + overwrite=True replace
    dest = tmp_path / "out" / "good.bin"
    assert store.download_verified(ref.hash, ref.size, dest) == dest
    assert dest.read_bytes() == payload

    with pytest.raises(FileExistsError):
        store.download_verified(ref.hash, ref.size, dest, overwrite=False)
    store.download_verified(ref.hash, ref.size, dest, overwrite=True)

    # Symlink dest rejected
    sym_dest = tmp_path / "sym.bin"
    os.symlink(dest, sym_dest)
    with pytest.raises(InvalidPathError):
        store.download_verified(ref.hash, ref.size, sym_dest, overwrite=True)

    # Opt-in unverified reader
    with store.open_unverified_reader(ref.hash, ref.size, buffer_size=8) as fh:
        assert fh.read(8) == payload[:8]
        fh.seek(0)
        assert fh.read() == payload
