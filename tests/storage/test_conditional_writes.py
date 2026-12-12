"""Tests for conditional writes, LocalCasLock, and verify_cas_support."""

import hashlib
import os
import stat
from concurrent.futures import ThreadPoolExecutor

import pytest

from kirin.exceptions import (
    CorruptManifestError,
    InvalidPathError,
    ObjectAlreadyExistsError,
    PreconditionFailedError,
    StorageNotSupportedError,
)
from kirin.storage.diagnostics import verify_cas_support
from kirin.storage.manifests import HEAD_MAX_BYTES
from kirin.storage.obstore_backend import resolve_backend
from kirin.storage.types import ObjectVersion


# @spec STOR-CAS-001, STOR-CAS-002, STOR-CAS-003, STOR-CAS-004, STOR-CAS-005
def test_put_if_absent_semantics_and_abort_on_exception(tmp_path):
    """put_if_absent supports empty/streamed writes, rejects duplicates, aborts on err."""
    for backend in (resolve_backend("memory://"), resolve_backend(tmp_path)):
        with pytest.raises(ValueError):
            backend.put_if_absent("blobs/00/11", b"x", chunk_size=0)

        # Empty bytes
        v_empty = backend.put_if_absent("blobs/e3/empty", b"")
        assert v_empty.e_tag is not None
        assert backend.get_bytes("blobs/e3/empty").data == b""

        # Duplicate rejected without overwrite
        with pytest.raises(ObjectAlreadyExistsError):
            backend.put_if_absent("blobs/e3/empty", b"overwritten")
        assert backend.get_bytes("blobs/e3/empty").data == b""

        # Streaming iterator success
        v_iter = backend.put_if_absent("blobs/01/stream", iter([b"hel", b"lo"]))
        assert v_iter.e_tag is not None
        assert backend.get_bytes("blobs/01/stream").data == b"hello"

        # Streaming iterator raises mid-stream -> key must NOT be created
        def failing_stream():
            yield b"partial"
            raise RuntimeError("boom")

        with pytest.raises(RuntimeError, match="boom"):
            backend.put_if_absent("blobs/02/aborted", failing_stream())
        assert backend.exists("blobs/02/aborted") is False


# @spec STOR-CAS-010, STOR-CAS-011, STOR-CAS-012
def test_put_if_match_guard_and_cas_conflicts(tmp_path):
    """put_if_match rejects empty ObjectVersion and enforces CAS on memory and local."""
    for backend in (resolve_backend("memory://"), resolve_backend(tmp_path)):
        # Entry guard before any lock/IO
        with pytest.raises(ValueError):
            backend.put_if_match(
                "datasets/sales/head.json",
                b"v1",
                ObjectVersion(e_tag=None, version=None),
            )

        # Missing target -> PreconditionFailedError
        with pytest.raises(PreconditionFailedError):
            backend.put_if_match(
                "datasets/sales/head.json",
                b"v1",
                ObjectVersion(e_tag='"0"', version=None),
            )

        v1 = backend.put_if_absent("datasets/sales/head.json", b"v1")
        v2 = backend.put_if_match("datasets/sales/head.json", b"v2", v1)
        assert v2 != v1
        assert backend.get_bytes("datasets/sales/head.json").data == b"v2"

        # Stale token rejected
        with pytest.raises(PreconditionFailedError):
            backend.put_if_match("datasets/sales/head.json", b"v3", v1)
        assert backend.get_bytes("datasets/sales/head.json").data == b"v2"


# @spec STOR-CAS-020, STOR-CAS-021, STOR-CAS-022, STOR-CAS-023, STOR-CAS-024, STOR-CAS-025, STOR-CAS-026, STOR-CAS-028, STOR-CAS-030
def test_local_cas_lock_permissions_digest_aba_and_concurrency(tmp_path):
    """LocalStore populates SHA-256 versions, sets 0700/0600 locks, serializes writers."""
    repo = tmp_path / "repo"
    backend = resolve_backend(repo)

    # Population matrix
    v_put = backend.put_if_absent("datasets/sales/head.json", b"v1")
    assert v_put.version == hashlib.sha256(b"v1").hexdigest()

    v_stream = backend.put_if_absent("blobs/aa/bb", iter([b"streamed"]))
    assert v_stream.version is None

    head_info = backend.head("datasets/sales/head.json")
    assert head_info.version.version is None

    resp = backend.get_bytes("datasets/sales/head.json")
    assert resp.info.version.version == hashlib.sha256(b"v1").hexdigest()

    # Digest mismatch rejected even if e_tag matches
    bad_digest_ver = ObjectVersion(
        e_tag=resp.info.version.e_tag, version=hashlib.sha256(b"wrong").hexdigest()
    )
    with pytest.raises(PreconditionFailedError):
        backend.put_if_match("datasets/sales/head.json", b"v2", bad_digest_ver)

    # Lock dir permissions default to 0o700 and lock file to 0o600 on POSIX
    locks_dir = repo / ".kirin-locks"
    assert locks_dir.is_dir()
    if os.name == "posix":
        assert (stat.S_IMODE(os.lstat(locks_dir).st_mode) & 0o077) == 0
        lock_files = list(locks_dir.iterdir())
        assert len(lock_files) == 1
        assert (stat.S_IMODE(os.lstat(lock_files[0]).st_mode) & 0o077) == 0

    # Concurrent threads racing on put_if_match: exactly 1 wins
    current_v = backend.get_bytes("datasets/sales/head.json").info.version

    def attempt(idx: int) -> bool:
        try:
            backend.put_if_match(
                "datasets/sales/head.json", f"winner-{idx}".encode(), current_v
            )
            return True
        except PreconditionFailedError:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(attempt, range(8)))
    assert sum(results) == 1

    # Oversize head on disk triggers CorruptManifestError inside LocalStore put_if_match
    oversize_repo = tmp_path / "oversize_repo"
    b2 = resolve_backend(oversize_repo)
    v_big = b2.put_if_absent("datasets/sales/head.json", b"x" * (HEAD_MAX_BYTES + 10))
    with pytest.raises(CorruptManifestError):
        b2.put_if_match("datasets/sales/head.json", b"small", v_big)

    # Symlinked .kirin-locks directory rejected with InvalidPathError
    sym_repo = tmp_path / "sym_repo"
    b3 = resolve_backend(sym_repo)
    target_dir = tmp_path / "outside_locks"
    target_dir.mkdir()
    os.symlink(target_dir, sym_repo / ".kirin-locks")
    with pytest.raises(InvalidPathError):
        b3.put_if_absent("datasets/sales/head.json", b"v1")


# @spec STOR-CAS-040, STOR-CAS-041, STOR-CAS-042, STOR-CAS-043, STOR-CAS-044
def test_verify_cas_support_passes_and_cleans_probes(tmp_path):
    """verify_cas_support verifies all 3 checks and cleans up probes cleanly."""
    for backend in (resolve_backend("memory://"), resolve_backend(tmp_path / "r")):
        verify_cas_support(backend)
        # No probe objects left behind on local disk
        if (tmp_path / "r" / ".kirin-probe").exists():
            assert list((tmp_path / "r" / ".kirin-probe").iterdir()) == []

    # Broken backend that silently ignores conditional writes -> StorageNotSupportedError
    class BrokenBackend:
        root_uri = "memory://broken"

        def __init__(self):
            self.data: dict[str, bytes] = {}
            self.deleted: list[str] = []

        def put_if_absent(self, key, data, *, chunk_size=1024):
            self.data[key] = data if isinstance(data, bytes) else b"".join(data)
            return ObjectVersion(e_tag='"1"', version=None)

        def put_if_match(self, key, data, expected_version):
            self.data[key] = data
            return ObjectVersion(e_tag='"2"', version=None)

        def exists(self, key):
            return key in self.data

        def delete(self, key, *, missing_ok=True):
            self.deleted.append(key)
            self.data.pop(key, None)

    broken = BrokenBackend()
    with pytest.raises(StorageNotSupportedError):
        verify_cas_support(broken)  # type: ignore[arg-type]
    # Probe cleanup ran in finally even on failure
    assert len(broken.deleted) >= 1
    assert broken.data == {}
