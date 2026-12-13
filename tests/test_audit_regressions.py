"""Targeted regression tests for implementation-audit findings."""

import pytest

from kirin import (
    CacheConfig,
    CacheError,
    Catalog,
    Commit,
    InvalidPathError,
    LocalCache,
    PreconditionFailedError,
)
from kirin.cache.materialize import materialize_commit
from kirin.cache.store import resolve_default_cache_dir
from kirin.engine.commits import CommitEngine
from kirin.engine.gc import GarbageCollector
from kirin.engine.types import FileAddition
from kirin.storage.manifests import validate_content_type
from kirin.storage.obstore_backend import ObstoreBackend, resolve_backend
from kirin.storage.types import ObjectVersion


# @spec ENG-CMT-004, ENG-GC-021, STOR-CAS-012
def test_memory_delimiter_listing_gc_and_cloud_missing_put_if_match():
    """Delimiter listing finds datasets on memory://, GC scans them, missing CAS fails."""
    backend = resolve_backend("memory://")
    engine = CommitEngine(backend)
    engine.create_dataset("sales")  # seeds README (1 live blob)
    assert engine.list_datasets() == ["sales"]

    r = engine.commit("sales", "init", add_files=[FileAddition("a.txt", b"live")])
    gc = GarbageCollector(backend, engine)
    rep = gc.collect(dry_run=True)
    assert rep.scanned_datasets == 1
    assert rep.live_blobs == 2  # README seed + a.txt
    assert rep.orphan_blobs == ()

    # Missing key on put_if_match -> PreconditionFailedError (even when store raises FileNotFoundError)
    ver = backend.put_if_absent(f"datasets/sales/commits/{'a' * 64}.json", b"{}")
    with pytest.raises(PreconditionFailedError):
        backend.put_if_match("datasets/sales/head.json", b"{}", ver)

    class MissingRaisingStore:
        def __init__(self):
            self.prefix = ""

    # Simulate non-local store raising FileNotFoundError from obstore.put
    fake_backend = ObstoreBackend(MissingRaisingStore(), root_uri="s3://bucket")
    with pytest.raises(PreconditionFailedError):
        import obstore

        orig_put = obstore.put

        def fake_put(*args, **kwargs):
            raise FileNotFoundError("404 missing")

        obstore.put = fake_put  # type: ignore[assignment]
        try:
            fake_backend.put_if_match(
                "datasets/sales/head.json",
                b"{}",
                ObjectVersion(e_tag='"1"', version=None),
            )
        finally:
            obstore.put = orig_put  # type: ignore[assignment]
    assert r.manifest.hash


# @spec CACHE-STOR-004, CACHE-STOR-005, CACHE-MAT-002, API-FILE-020, STOR-FMT-023
def test_cache_env_whitespace_file_blocker_value_error_and_rfc7230_mime(
    monkeypatch, tmp_path
):
    """Whitespace env var raises CacheError; intermediate regular file raises InvalidPathError."""
    monkeypatch.setenv("KIRIN_CACHE_DIR", "   ")
    with pytest.raises(CacheError):
        resolve_default_cache_dir()

    # Full RFC 7230 tchar MIME types accepted
    assert validate_content_type("application/vnd.x~y") == "application/vnd.x~y"

    # Commit.from_manifest with cache but no root_uri raises ValueError (not AssertionError)
    cat = Catalog("memory://")
    ds = cat.create_dataset("ds")
    res = ds.commit("init", add_files={"sub/a.txt": b"hello"})
    cache = LocalCache(CacheConfig(cache_dir=tmp_path / "cache"))
    c_no_uri = Commit.from_manifest(
        res.manifest, cat.engine.blob_store, cache=cache, root_uri=None
    )
    with pytest.raises(ValueError):
        c_no_uri.download_file("sub/a.txt", tmp_path / "out.txt")
    with pytest.raises(ValueError):
        c_no_uri.materialize(tmp_path / "mat")

    # Intermediate regular file blocking directory creation raises InvalidPathError
    dest = tmp_path / "blocked"
    dest.mkdir()
    (dest / "sub").write_text("not a directory")
    with pytest.raises(InvalidPathError):
        materialize_commit(res.manifest, cat.engine.blob_store, dest)
