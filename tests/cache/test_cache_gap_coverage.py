"""Coverage gap tests for cache: reflink/hardlink paths, fork handlers, eviction busy, symlink."""

import errno
import os
import sys

import pytest

from kirin.cache.materialize import (
    LocalFileView,
    copy_or_reflink,
    materialize_commit,
)
from kirin.cache.store import LocalCache
from kirin.cache.types import CacheConfig
from kirin.engine.commits import CommitEngine
from kirin.engine.types import FileAddition
from kirin.exceptions import CacheError, CachePermissionError
from kirin.storage.obstore_backend import resolve_backend


def make_commit(tmp_path, name="ds"):
    engine = CommitEngine(resolve_backend(tmp_path / "repo"))
    res = engine.commit(name, "c1", add_files=[FileAddition("a.txt", b"hello world")])
    return engine, res.manifest


# @spec CACHE-MAT-005, CACHE-MAT-006
def test_copy_or_reflink_auto_falls_back_and_explicit_reflink_raises(
    tmp_path, monkeypatch
):
    """link_mode='auto' falls back to copy on EXDEV; explicit 'reflink' raises CacheError."""
    src = tmp_path / "src.bin"
    src.write_bytes(b"reflink-payload")
    dst = tmp_path / "dst.bin"

    import kirin.cache.materialize as mat

    def fake_reflink(source, tmp):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(mat, "attempt_reflink_to_temp", fake_reflink)

    # auto -> transparent copy fallback
    copy_or_reflink(src, dst, mode="auto", overwrite=False)
    assert dst.read_bytes() == b"reflink-payload"

    # explicit reflink -> CacheError
    dst2 = tmp_path / "dst2.bin"
    with pytest.raises(CacheError):
        copy_or_reflink(src, dst2, mode="reflink", overwrite=False)
    assert not dst2.exists()

    # other OSError propagates (not swallowed)
    def fake_eio(source, tmp):
        raise OSError(5, "I/O error")

    monkeypatch.setattr(mat, "attempt_reflink_to_temp", fake_eio)
    dst3 = tmp_path / "dst3.bin"
    with pytest.raises(OSError):
        copy_or_reflink(src, dst3, mode="auto", overwrite=False)
    assert not dst3.exists()


# @spec CACHE-MAT-008
def test_copy_or_reflink_hardlink_success_and_fallback(tmp_path, monkeypatch):
    """Explicit hardlink shares inode read-only; falls back to copy on verification failure."""
    if sys.platform == "win32" or os.geteuid() == 0:
        pytest.skip("hardlink chmod semantics require non-root POSIX")
    src = tmp_path / "src.bin"
    src.write_bytes(b"hardlink-payload")
    src.chmod(0o600)
    dst = tmp_path / "dst.bin"

    copy_or_reflink(src, dst, mode="hardlink", overwrite=False)
    assert dst.read_bytes() == b"hardlink-payload"
    assert os.lstat(src).st_ino == os.lstat(dst).st_ino
    assert (os.lstat(dst).st_mode & 0o222) == 0  # read-only

    # Verification failure -> copy fallback. Patch lstat so the inode check
    # on src2 reports a bogus inode, then compare with the *real* lstat so the
    # assertion cannot be satisfied by the patched values.
    src2 = tmp_path / "src2.bin"
    src2.write_bytes(b"fallback-payload")
    src2.chmod(0o600)
    dst2 = tmp_path / "dst2.bin"

    import kirin.cache.materialize as mat

    real_lstat = os.lstat

    class _FakeStat:
        st_ino = 999
        st_dev = 999
        st_mode = 0o100644

    monkeypatch.setattr(
        mat.os,
        "lstat",
        lambda p, *a, **k: _FakeStat()
        if str(p).endswith("src2.bin")
        else real_lstat(p, *a, **k),
    )

    copy_or_reflink(src2, dst2, mode="hardlink", overwrite=False)
    monkeypatch.undo()
    assert dst2.read_bytes() == b"fallback-payload"
    assert real_lstat(src2).st_ino != real_lstat(dst2).st_ino  # distinct copy
    assert (real_lstat(dst2).st_mode & 0o222) != 0  # a copy stays writable


# @spec CACHE-MAT-016
def test_materialize_warns_when_link_mode_ignored_without_cache(tmp_path):
    """Explicit link_mode with cache=None logs a warning and performs a plain download."""
    from loguru import logger

    engine, manifest = make_commit(tmp_path)
    dest = tmp_path / "out"
    messages: list[str] = []
    sink_id = logger.add(lambda msg: messages.append(str(msg)), level="WARNING")
    try:
        rep = materialize_commit(
            manifest, engine.blob_store, dest, link_mode="hardlink"
        )
    finally:
        logger.remove(sink_id)
    assert rep.cache_misses == 1
    assert any("link_mode" in m for m in messages)


# @spec CACHE-STOR-010
def test_symlink_planted_inside_cache_rejected(tmp_path):
    """A symlink planted inside the cache tree is rejected with CachePermissionError on blob reads."""
    cache = LocalCache(CacheConfig(cache_dir=tmp_path / "cache"))
    backend_dir = tmp_path / "repo"
    from kirin.storage.obstore_backend import resolve_backend

    engine = CommitEngine(resolve_backend(backend_dir))
    res = engine.commit("ds", "c1", add_files=[FileAddition("a.txt", b"payload")])
    entry = res.manifest.files["a.txt"]

    cache.get_or_fetch_blob(
        engine.blob_store, engine.backend.root_uri, entry.hash, entry.size
    )

    # Replace blob shard directory with a symlink escaping the cache
    shard_dir = cache.blob_path(engine.backend.root_uri, entry.hash).parent
    outside = tmp_path / "outside"
    outside.mkdir()
    real_blob = shard_dir / entry.hash[2:]
    real_blob.unlink()
    shard_dir.rmdir()
    os.symlink(outside, shard_dir)

    with pytest.raises(CachePermissionError):
        cache.get_blob_path(engine.backend.root_uri, entry.hash, entry.size)


# @spec CACHE-EVCT-005
def test_evict_returns_skipped_busy_when_lock_held(tmp_path):
    """evict() returns skipped_busy=True when another holder owns .evict.lock."""
    if sys.platform == "win32":
        pytest.skip("flock-based .evict.lock is POSIX-only")
    import fcntl

    cache = LocalCache(CacheConfig(cache_dir=tmp_path / "cache"))
    engine, manifest = make_commit(tmp_path)
    entry = manifest.files["a.txt"]
    cache.get_or_fetch_blob(
        engine.blob_store, engine.backend.root_uri, entry.hash, entry.size
    )

    # flock is per-open-file-description, so a second fd on the same lock
    # file cannot acquire it non-blockingly while the first holds it. The lock
    # file is created lazily on first eviction, so create it explicitly here.
    lock_path = cache.cache_dir / ".evict.lock"
    lock_path.touch(mode=0o600, exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        rep = cache.evict()
        assert rep.skipped_busy is True
        assert rep.evicted_blobs == 0
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    # Once released, eviction proceeds normally.
    rep2 = cache.evict()
    assert rep2.skipped_busy is False


# @spec CACHE-MAT-024, CACHE-MAT-026
def test_fork_hook_marks_inherited_views_inactive_without_deleting_staging(
    tmp_path, monkeypatch
):
    """The after_in_child hook disables inherited views but never deletes staging.

    The hook runs in the *child*. We simulate that by calling the hook and
    then making the view believe it is being exited from a different PID, which
    is the exact situation the ``owner_pid`` guard protects.
    """
    import kirin.cache.materialize as mat

    engine, manifest = make_commit(tmp_path)

    # --- Scenario 1: a forked child exits an inherited view; staging must survive ---
    view = LocalFileView(manifest, engine.blob_store)
    with view as files:
        staged = files["a.txt"]
        staging_root = view.staging_dir
        parent_pid = view.owner_pid
        assert staged.exists()

        mat.invalidate_views_after_fork()
        assert view.state == "closed"
        with pytest.raises(RuntimeError):
            _ = view["a.txt"]
        # Child exiting the view must NOT remove the parent's staging dir.
        with monkeypatch.context() as mp:
            mp.setattr(mat.os, "getpid", lambda: parent_pid + 1)
            view.__exit__(None, None, None)
        assert staging_root is not None and staging_root.exists()
        assert staged.exists()

    # --- Scenario 2: same-process invalidation still cleans up on exit ---
    view_same = LocalFileView(manifest, engine.blob_store)
    with view_same as files_same:
        assert files_same["a.txt"].exists()
        root_same = view_same.staging_dir
        mat.invalidate_views_after_fork()  # disables, but PID is unchanged
        view_same.__exit__(None, None, None)
        assert not root_same.exists()

    # --- Scenario 3: a fresh parent view exits normally and cleans up ---
    view2 = LocalFileView(manifest, engine.blob_store)
    with view2 as files2:
        assert files2["a.txt"].exists()
        root2 = view2.staging_dir
    assert root2 is not None and not root2.exists()


# @spec CACHE-EVCT-021
def test_clear_reports_remaining_bytes_accurately_on_single_catalog(tmp_path):
    """clear(root_uri=...) computes remaining_bytes across other namespaces."""
    cache = LocalCache(CacheConfig(cache_dir=tmp_path / "cache"))

    b1 = resolve_backend("memory://")
    b2 = resolve_backend("memory://")
    e1 = CommitEngine(b1)
    e2 = CommitEngine(b2)
    r1 = e1.commit("ds", "c1", add_files=[FileAddition("a.txt", b"aaaa")])
    r2 = e2.commit("ds", "c1", add_files=[FileAddition("b.txt", b"bbbbbbbb")])
    cache.get_or_fetch_blob(
        e1.blob_store, b1.root_uri, r1.manifest.files["a.txt"].hash, 4
    )
    cache.get_or_fetch_blob(
        e2.blob_store, b2.root_uri, r2.manifest.files["b.txt"].hash, 8
    )
    rep = cache.clear(root_uri=b1.root_uri)
    assert rep.skipped_busy is False
    assert rep.remaining_bytes == 8


# @spec CACHE-STOR-021
def test_get_blob_path_verify_on_hit_size_mode(tmp_path):
    """verify_on_hit='size' accepts same-size tampering (documented tradeoff)."""
    cache = LocalCache(CacheConfig(cache_dir=tmp_path / "cache", verify_on_hit="size"))
    engine, manifest = make_commit(tmp_path)
    entry = manifest.files["a.txt"]
    path, _ = cache.get_or_fetch_blob(
        engine.blob_store, engine.backend.root_uri, entry.hash, entry.size
    )
    path.write_bytes(b"X" * entry.size)  # same size, different bytes
    assert cache.get_blob_path(engine.backend.root_uri, entry.hash, entry.size) == path
