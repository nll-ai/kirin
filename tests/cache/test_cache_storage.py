"""Tests for LocalCache storage, permissions, CommitCache, and open_verified_blob."""

import os
import stat
from concurrent.futures import ThreadPoolExecutor

import pytest

from kirin.cache.store import (
    LocalCache,
    default_cache_enabled,
    open_verified_blob,
    resolve_default_cache_dir,
)
from kirin.cache.types import CacheConfig
from kirin.engine.blobs import BlobStore
from kirin.engine.commits import CommitEngine
from kirin.engine.types import FileAddition
from kirin.exceptions import (
    CacheEntryTooLargeError,
    CacheError,
    CachePermissionError,
    IntegrityError,
    ObjectNotFoundError,
)
from kirin.storage.layout import blob_key
from kirin.storage.obstore_backend import resolve_backend


# @spec CACHE-STOR-001, CACHE-STOR-002, CACHE-STOR-003, CACHE-STOR-004,
#       CACHE-STOR-005
def test_default_policy_config_validation_and_env_resolution(monkeypatch, tmp_path):
    """default_cache_enabled, CacheConfig validation, and absolute env resolution."""
    assert default_cache_enabled("file:///tmp/repo") is False
    assert default_cache_enabled("memory://id-1234") is False
    assert default_cache_enabled("s3://bucket/prefix") is True
    assert default_cache_enabled("gs://bucket/prefix") is True
    assert default_cache_enabled("https://example.com/repo") is True

    cfg = CacheConfig()
    assert cfg.verify_on_hit == "sha256"
    assert cfg.namespace == "per_catalog"
    assert cfg.max_bytes == 10 * 1024**3

    with pytest.raises(ValueError):
        CacheConfig(max_bytes=0)
    with pytest.raises(ValueError):
        CacheConfig(max_bytes=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        CacheConfig(namespace="bad")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        CacheConfig(verify_on_hit="bad")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        CacheConfig(max_manifest_bytes=0)

    # Relative KIRIN_CACHE_DIR -> CacheError
    monkeypatch.setenv("KIRIN_CACHE_DIR", "relative/cache")
    with pytest.raises(CacheError):
        resolve_default_cache_dir()

    abs_dir = tmp_path / "custom_cache"
    monkeypatch.setenv("KIRIN_CACHE_DIR", str(abs_dir))
    assert resolve_default_cache_dir() == abs_dir


# @spec CACHE-STOR-006, CACHE-STOR-007, CACHE-STOR-008, CACHE-STOR-009,
#       CACHE-STOR-010, CACHE-STOR-011
def test_cache_root_permissions_symlink_guard_and_concurrent_fill(tmp_path):
    """Cache enforces 0700/0600, rejects symlinks/wide perms, converges concurrent fills."""
    cache_dir = tmp_path / "kirin_cache"
    cache = LocalCache(CacheConfig(cache_dir=cache_dir))

    if os.name == "posix":
        mode = stat.S_IMODE(os.lstat(cache_dir).st_mode)
        assert mode == 0o700

        # Overly permissive existing cache root -> CachePermissionError
        bad_perm = tmp_path / "wide_cache"
        bad_perm.mkdir(mode=0o755)
        os.chmod(bad_perm, 0o755)
        with pytest.raises(CachePermissionError):
            LocalCache(CacheConfig(cache_dir=bad_perm))

    # Symlink cache root -> CachePermissionError
    sym_root = tmp_path / "sym_cache"
    os.symlink(cache_dir, sym_root)
    with pytest.raises(CachePermissionError):
        LocalCache(CacheConfig(cache_dir=sym_root))

    # Concurrent blob fills converge cleanly to verified 0600 file
    backend = resolve_backend("memory://")
    blob_store = BlobStore(backend)
    payload = b"concurrent cached payload" * 100
    ref = blob_store.put_blob(payload)

    def fetch(_: int):
        return cache.get_or_fetch_blob(blob_store, backend.root_uri, ref.hash, ref.size)

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(fetch, range(6)))

    paths = {p for p, _ in results}
    assert len(paths) == 1
    cached_path = next(iter(paths))
    assert cached_path.read_bytes() == payload
    if os.name == "posix":
        assert (stat.S_IMODE(os.lstat(cached_path).st_mode) & 0o077) == 0


# @spec CACHE-STOR-012, CACHE-STOR-013, CACHE-STOR-014, CACHE-STOR-015,
#       CACHE-STOR-016
def test_commit_cache_hit_self_heal_and_oversize_skip(tmp_path):
    """LocalCache verifies commits on hit, self-heals corruption, skips oversize."""
    cache = LocalCache(
        CacheConfig(cache_dir=tmp_path / "c", max_manifest_bytes=1024 * 1024)
    )
    backend = resolve_backend("memory://")
    engine = CommitEngine(backend, commit_cache=cache)

    r1 = engine.commit("sales", "first", add_files=[FileAddition("a.txt", b"hello")])
    commit_hash = r1.manifest.hash

    # Hit from disk cache returns verified manifest
    cached = cache.get_commit(backend.root_uri, "sales", commit_hash)
    assert cached == r1.manifest

    # Corrupt cached commit file on disk -> self-heal unlink + miss -> engine refetches
    commit_files = list((tmp_path / "c").rglob(f"{commit_hash}.json"))
    assert len(commit_files) == 1
    commit_files[0].write_bytes(b"{corrupted")
    assert cache.get_commit(backend.root_uri, "sales", commit_hash) is None
    assert not commit_files[0].exists()
    # CommitEngine transparently refetches from backend
    assert engine.get_commit("sales", commit_hash) == r1.manifest

    # Oversize manifest skipped cleanly by put_commit
    tiny_cache = LocalCache(
        CacheConfig(cache_dir=tmp_path / "tiny", max_manifest_bytes=10)
    )
    tiny_cache.put_commit(backend.root_uri, "sales", b"x" * 20, r1.manifest)
    assert tiny_cache.get_commit(backend.root_uri, "sales", commit_hash) is None


# @spec CACHE-STOR-020, CACHE-STOR-021, CACHE-STOR-022, CACHE-STOR-023,
#       CACHE-STOR-024, CACHE-STOR-025, CACHE-STOR-026, CACHE-STOR-027
def test_blob_hit_sha256_self_heal_oversize_and_open_verified(tmp_path):
    """Default sha256 verify_on_hit catches same-size corruption; open_verified works."""
    cache = LocalCache(CacheConfig(cache_dir=tmp_path / "c", max_bytes=1024))
    backend = resolve_backend("memory://")
    blob_store = BlobStore(backend)

    payload = b"original-verified-bytes"
    ref = blob_store.put_blob(payload)

    cached_path, hit1 = cache.get_or_fetch_blob(
        blob_store, backend.root_uri, ref.hash, ref.size
    )
    assert hit1 is False
    _, hit2 = cache.get_or_fetch_blob(blob_store, backend.root_uri, ref.hash, ref.size)
    assert hit2 is True

    # Tamper same-size bytes on disk -> default verify_on_hit="sha256" self-heals!
    cached_path.write_bytes(b"TAMPERED-verified-bytes")
    assert cache.get_blob_path(backend.root_uri, ref.hash, ref.size) is None
    assert not cached_path.exists()

    # Refetch restores clean bytes
    with open_verified_blob(
        blob_store, ref.hash, ref.size, cache=cache, root_uri=backend.root_uri
    ) as fh:
        assert fh.read() == payload

    # Oversize blob -> CacheEntryTooLargeError on get_or_fetch_blob, fallback on open
    big_payload = b"z" * 2048
    big_ref = blob_store.put_blob(big_payload)
    with pytest.raises(CacheEntryTooLargeError):
        cache.get_or_fetch_blob(
            blob_store, backend.root_uri, big_ref.hash, big_ref.size
        )
    with open_verified_blob(
        blob_store, big_ref.hash, big_ref.size, cache=cache, root_uri=backend.root_uri
    ) as fh:
        assert fh.read() == big_payload

    # Missing remote blob propagates ObjectNotFoundError (NOT swallowed by OSError!)
    with pytest.raises(ObjectNotFoundError):
        with open_verified_blob(
            blob_store, "f" * 64, 10, cache=cache, root_uri=backend.root_uri
        ):
            pass

    # Remote tampered blob propagates IntegrityError
    bad_hash = "e" * 64
    backend.put_if_absent(blob_key(bad_hash), b"corrupt")
    with pytest.raises(IntegrityError):
        with open_verified_blob(
            blob_store, bad_hash, 7, cache=cache, root_uri=backend.root_uri
        ):
            pass

    # cache set without root_uri -> ValueError
    with pytest.raises(ValueError):
        with open_verified_blob(blob_store, ref.hash, ref.size, cache=cache):
            pass
