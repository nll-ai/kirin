"""Tests for materialize_commit, copy_or_reflink, and LocalFileView."""

import os
import stat

import pytest

from kirin.cache.materialize import LocalFileView, materialize_commit
from kirin.cache.store import LocalCache
from kirin.cache.types import CacheConfig
from kirin.engine.commits import CommitEngine
from kirin.engine.types import FileAddition
from kirin.exceptions import (
    CacheError,
    CommitFileNotFoundError,
    InvalidPathError,
)
from kirin.storage.obstore_backend import resolve_backend


# @spec CACHE-MAT-001, CACHE-MAT-002, CACHE-MAT-003, CACHE-MAT-004,
#       CACHE-MAT-005, CACHE-MAT-006, CACHE-MAT-007, CACHE-MAT-008,
#       CACHE-MAT-010, CACHE-MAT-011, CACHE-MAT-012, CACHE-MAT-013,
#       CACHE-MAT-014, CACHE-MAT-015, CACHE-MAT-016, CACHE-MAT-030,
#       CACHE-MAT-032
def test_materialize_commit_cached_uncached_symlinks_and_modes(tmp_path):
    """materialize_commit stages safely with reflinks/copies, symlink guards, modes."""
    backend = resolve_backend("memory://")
    engine = CommitEngine(backend)
    cache = LocalCache(CacheConfig(cache_dir=tmp_path / "cache"))

    res = engine.commit(
        "ds",
        "init",
        add_files=[
            FileAddition("raw/train.csv", b"x,y\n1,2\n"),
            FileAddition("eval/test.csv", b"x,y\n3,4\n"),
        ],
    )
    commit = res.manifest

    # Uncached checkout
    dest1 = tmp_path / "out1"
    rep1 = materialize_commit(commit, engine.blob_store, dest1)
    assert rep1.cache_hits == 0
    assert rep1.cache_misses == 2
    assert rep1.total_bytes == len(b"x,y\n1,2\n") + len(b"x,y\n3,4\n")
    assert (dest1 / "raw/train.csv").read_bytes() == b"x,y\n1,2\n"
    assert (dest1 / "eval/test.csv").read_bytes() == b"x,y\n3,4\n"

    # overwrite=False rejects existing file before writing
    with pytest.raises(FileExistsError):
        materialize_commit(commit, engine.blob_store, dest1, overwrite=False)

    # Cached checkout (miss -> populate, then second checkout -> hit)
    dest2 = tmp_path / "out2"
    rep2 = materialize_commit(
        commit,
        engine.blob_store,
        dest2,
        cache=cache,
        root_uri=backend.root_uri,
        paths=["raw/train.csv"],
    )
    assert list(rep2.files.keys()) == ["raw/train.csv"]
    assert rep2.cache_misses == 1
    assert rep2.cache_hits == 0

    dest3 = tmp_path / "out3"
    rep3 = materialize_commit(
        commit,
        engine.blob_store,
        dest3,
        cache=cache,
        root_uri=backend.root_uri,
        paths=["raw/train.csv"],
    )
    assert rep3.cache_hits == 1
    assert rep3.cache_misses == 0

    # Editing checked-out file does NOT corrupt cached blob!
    (dest3 / "raw/train.csv").write_bytes(b"MUTATED!")
    cached_p = cache.get_blob_path(
        backend.root_uri,
        commit.files["raw/train.csv"].hash,
        commit.files["raw/train.csv"].size,
    )
    assert cached_p is not None
    assert cached_p.read_bytes() == b"x,y\n1,2\n"

    # Missing subset path raises CommitFileNotFoundError before creating dest
    with pytest.raises(CommitFileNotFoundError):
        materialize_commit(commit, engine.blob_store, tmp_path / "m", paths=["no.csv"])

    # Pre-existing symlink inside dest_dir rejected upfront with InvalidPathError
    dest_sym = tmp_path / "sym_dest"
    dest_sym.mkdir()
    outside = tmp_path / "outside_dir"
    outside.mkdir()
    os.symlink(outside, dest_sym / "raw")
    with pytest.raises(InvalidPathError):
        materialize_commit(commit, engine.blob_store, dest_sym)

    # Symlink dest_dir rejected
    sym_root = tmp_path / "sym_root"
    os.symlink(outside, sym_root)
    with pytest.raises(InvalidPathError):
        materialize_commit(commit, engine.blob_store, sym_root)

    # Hardlink with verify_on_hit="size" rejected with CacheError
    size_cache = LocalCache(
        CacheConfig(cache_dir=tmp_path / "size_c", verify_on_hit="size")
    )
    with pytest.raises(CacheError):
        materialize_commit(
            commit,
            engine.blob_store,
            tmp_path / "hl_bad",
            cache=size_cache,
            root_uri=backend.root_uri,
            link_mode="hardlink",
        )


# @spec CACHE-MAT-020, CACHE-MAT-021, CACHE-MAT-022, CACHE-MAT-023,
#       CACHE-MAT-024, CACHE-MAT-025
def test_local_file_view_mapping_contract_and_cleanup(tmp_path):
    """LocalFileView enforces Mapping invariants, lazy fetch, 0700 staging, cleanup."""
    backend = resolve_backend("memory://")
    engine = CommitEngine(backend)
    cache = LocalCache(CacheConfig(cache_dir=tmp_path / "cache"))

    res = engine.commit(
        "ds",
        "init",
        add_files=[
            FileAddition("b/two.txt", b"two"),
            FileAddition("a/one.txt", b"one"),
        ],
    )
    commit = res.manifest

    # hardlink forbidden on LocalFileView; cache without root_uri -> ValueError
    with pytest.raises(ValueError):
        LocalFileView(
            commit,
            engine.blob_store,
            cache=cache,
            root_uri=backend.root_uri,
            link_mode="hardlink",  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError):
        LocalFileView(commit, engine.blob_store, cache=cache)

    view = LocalFileView(
        commit, engine.blob_store, cache=cache, root_uri=backend.root_uri
    )
    # Access before __enter__ -> RuntimeError
    with pytest.raises(RuntimeError):
        _ = view["a/one.txt"]

    staging_root = None
    with view as files:
        assert len(files) == 2
        assert list(files.keys()) == ["a/one.txt", "b/two.txt"]
        assert "a/one.txt" in files
        assert 123 not in files
        assert "../escape" not in files
        assert files.materialized_paths() == ()

        # Invalid/missing keys map to KeyError (so .get() returns None!)
        assert files.get("../escape") is None
        assert files.get("missing.txt") is None
        with pytest.raises(KeyError):
            _ = files["../escape"]

        # Lazy fetch of one file
        p_one = files["a/one.txt"]
        assert p_one.read_bytes() == b"one"
        assert p_one.name == "one.txt"
        assert files.materialized_paths() == ("a/one.txt",)
        staging_root = p_one.parent.parent
        if os.name == "posix":
            assert stat.S_IMODE(os.lstat(staging_root).st_mode) == 0o700

        # .items() visits ALL files lazily (fixes v1 LazyLocalFiles bug!)
        items = dict(files.items())
        assert sorted(items.keys()) == ["a/one.txt", "b/two.txt"]
        assert items["b/two.txt"].read_bytes() == b"two"

    # Staging dir cleaned up on exit; post-exit access and re-entry raise RuntimeError
    assert staging_root is not None
    assert not staging_root.exists()
    with pytest.raises(RuntimeError):
        _ = view["a/one.txt"]
    with pytest.raises(RuntimeError):
        with view:
            pass
