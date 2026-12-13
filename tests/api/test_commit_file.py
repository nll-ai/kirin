"""Tests for Commit and File public facades, streaming, downloads, and views."""

import os

import pytest

from kirin import (
    CacheConfig,
    Catalog,
    CommitFileNotFoundError,
    InvalidPathError,
    LocalCache,
    PayloadTooLargeError,
)


# @spec API-FILE-001, API-FILE-002, API-FILE-003, API-FILE-004, API-FILE-005,
#       API-FILE-006, API-FILE-007, API-FILE-008, API-FILE-009, API-FILE-030
def test_file_properties_equality_hashing_and_reads(tmp_path):
    """File is immutable, hashable, supports verified/unverified open and streaming."""
    cache = LocalCache(CacheConfig(cache_dir=tmp_path / "cache"))
    catalog = Catalog("memory://", cache=cache)
    ds = catalog.create_dataset("docs")
    ds.commit(
        "add file",
        add_files={"nested/hello.txt": b"hello kirin\nline 2\n"},
    )

    commit = ds.current_commit
    assert commit is not None
    fobj = commit.get_file("nested/hello.txt")
    assert fobj is not None
    assert fobj.path == "nested/hello.txt"
    assert fobj.name == "hello.txt"
    assert fobj.short_hash == fobj.hash[:8]
    assert fobj.size == len(b"hello kirin\nline 2\n")
    assert fobj.content_type == "text/plain"
    assert repr(fobj) == (
        f"File(path='nested/hello.txt', hash={fobj.short_hash!r}, size={fobj.size})"
    )

    # Hashable and equal across lookups
    fobj2 = ds.get_file("nested/hello.txt")
    assert fobj == fobj2
    assert hash(fobj) == hash(fobj2)
    assert len({fobj, fobj2}) == 1

    # read_bytes, max_bytes, read_text, iter_chunks
    assert fobj.read_bytes() == b"hello kirin\nline 2\n"
    assert fobj.read_text() == "hello kirin\nline 2\n"
    with pytest.raises(ValueError):
        fobj.read_bytes(max_bytes=0)
    with pytest.raises(PayloadTooLargeError):
        fobj.read_bytes(max_bytes=4)
    with fobj.iter_chunks(chunk_size=5) as chunks:
        assert b"".join(chunks) == b"hello kirin\nline 2\n"

    # open verified (rb and r) and unverified (verify=False)
    with pytest.raises(ValueError):
        with fobj.open("wb"):  # type: ignore[arg-type]
            pass
    with fobj.open("rb", verify=True) as fh:
        assert fh.read() == b"hello kirin\nline 2\n"
    with fobj.open("r", verify=True) as fh:
        assert fh.readline() == "hello kirin\n"
    with fobj.open("rb", verify=False, buffer_size=8) as fh:
        assert fh.read() == b"hello kirin\nline 2\n"
    with fobj.open("r", verify=False, buffer_size=8) as fh:
        assert fh.read() == "hello kirin\nline 2\n"


# @spec API-FILE-010, API-FILE-011, API-FILE-012, API-FILE-013
def test_file_download_to_cached_uncached_and_containment(tmp_path):
    """File.download_to enforces identical symlink, '..' tail, and overwrite safety."""
    cache = LocalCache(CacheConfig(cache_dir=tmp_path / "cache"))
    for c_opt in (cache, False):
        catalog = Catalog("memory://", cache=c_opt)
        ds = catalog.create_dataset("dl")
        ds.commit("init", add_files={"data.bin": b"download-me"})
        fobj = ds.get_file("data.bin")
        assert fobj is not None

        tag = "cached" if c_opt else "uncached"
        dest = tmp_path / tag / "sub" / "data.bin"
        out = fobj.download_to(dest)
        assert out == dest
        assert dest.read_bytes() == b"download-me"

        # overwrite=False rejects existing file
        with pytest.raises(FileExistsError):
            fobj.download_to(dest, overwrite=False)
        fobj.download_to(dest, overwrite=True)

        # Symlink dest rejected
        sym = tmp_path / f"{tag}_sym.bin"
        os.symlink(dest, sym)
        with pytest.raises(InvalidPathError):
            fobj.download_to(sym, overwrite=True)

        # ".." inside non-existent tail rejected with InvalidPathError
        bad_tail = tmp_path / tag / "newdir" / ".." / "out.bin"
        with pytest.raises(InvalidPathError):
            fobj.download_to(bad_tail)


# @spec API-FILE-020, API-FILE-021, API-FILE-022, API-FILE-023, API-FILE-024
def test_commit_facade_properties_repr_delegation_and_diff(tmp_path):
    """Commit exposes immutable metadata, truncated repr, materialize, local_files."""
    catalog = Catalog("memory://")
    # Opt out of the README seed so is_initial/diff assertions see one clean commit.
    ds = catalog.create_dataset("models", seed_readme=False)
    long_msg = "A" * 70
    ds.commit(long_msg, add_files={"a.txt": b"one"})
    c1 = ds.current_commit
    assert c1 is not None
    assert c1.is_initial is True
    assert c1.file_count == 1
    assert c1.total_size == 3
    assert c1.short_hash == c1.hash[:8]
    assert ("'" + "A" * 57 + "...'") in repr(c1)

    assert c1.get_file("../bad") is None
    assert c1.has_file("../bad") is False
    assert c1.has_file("a.txt") is True
    with pytest.raises(CommitFileNotFoundError):
        c1.read_bytes("missing.txt")

    ds.commit("second", add_files={"b.txt": b"two"})
    c2 = ds.current_commit
    assert c2 is not None
    assert c1 != c2
    assert len({c1, c2}) == 2
    assert list(c1.diff(c2).added_files.keys()) == ["b.txt"]

    rep = c2.materialize(tmp_path / "checkout")
    assert set(rep.files.keys()) == {"a.txt", "b.txt"}
    with c2.local_files() as files:
        assert files["a.txt"].read_bytes() == b"one"
        assert files["b.txt"].read_bytes() == b"two"
