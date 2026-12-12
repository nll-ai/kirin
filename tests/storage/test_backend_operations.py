"""Tests for StorageBackend protocol, ObstoreBackend operations, and URI safety."""

import ast
import os
import pathlib
from datetime import datetime, timezone

import pytest
from obstore.store import HTTPStore, LocalStore, MemoryStore

from kirin.exceptions import (
    InvalidPathError,
    ObjectNotFoundError,
    PayloadTooLargeError,
    StorageConfigError,
    StorageError,
    StorageNotSupportedError,
)
from kirin.storage.backend import StorageBackend
from kirin.storage.obstore_backend import (
    ObstoreBackend,
    from_obstore_meta,
    from_obstore_put_result,
    resolve_backend,
)
from kirin.storage.sanitize import sanitize_uri, scrub_error_text
from kirin.storage.types import ObjectVersion


# @spec STOR-OPS-001, STOR-OPS-002, STOR-OPS-003
def test_protocol_boundary_and_single_obstore_import():
    """Only obstore_backend imports obstore; protocol omits unconditional overwrite."""
    assert not hasattr(StorageBackend, "put_overwrite")
    backend = resolve_backend("memory://")
    assert isinstance(backend, StorageBackend)

    # AST scan of kirin/storage ensures only obstore_backend.py imports obstore
    storage_dir = pathlib.Path("kirin/storage")
    for py_file in storage_dir.glob("*.py"):
        tree = ast.parse(py_file.read_text())
        imports = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imports.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.add(node.module.split(".")[0])
        if py_file.name == "obstore_backend.py":
            assert "obstore" in imports
        else:
            assert "obstore" not in imports, f"Unexpected obstore import in {py_file}"


# @spec STOR-OPS-005, STOR-OPS-006
def test_object_version_validation_and_obstore_conversion():
    """ObjectVersion rejects empty strings; conversion normalizes empty strings/UTC."""
    with pytest.raises(ValueError):
        ObjectVersion(e_tag="", version=None)
    with pytest.raises(ValueError):
        ObjectVersion(e_tag=None, version="")

    naive = datetime(2026, 12, 11, 12, 0, 0)
    info = from_obstore_meta(
        {
            "path": "blobs/ab/cd",
            "size": 4,
            "last_modified": naive,
            "e_tag": "",
            "version": "",
        }
    )
    assert info.last_modified.tzinfo == timezone.utc
    assert info.version == ObjectVersion(e_tag=None, version=None)

    ver = from_obstore_put_result({"e_tag": "", "version": None})
    assert ver == ObjectVersion(e_tag=None, version=None)


# @spec STOR-OPS-010, STOR-OPS-011, STOR-OPS-012, STOR-OPS-013, STOR-OPS-014
def test_resolve_backend_local_file_and_options_rejection(tmp_path):
    """URI routing handles local paths, file://, injected backends, and bad options."""
    b_mem = resolve_backend("memory://")
    assert resolve_backend(b_mem) is b_mem

    with pytest.raises(StorageConfigError):
        resolve_backend(b_mem, storage_options={"k": "v"})
    with pytest.raises(StorageConfigError):
        resolve_backend(MemoryStore(), storage_options={"k": "v"})
    with pytest.raises(StorageConfigError):
        resolve_backend(tmp_path, storage_options={"k": "v"})
    with pytest.raises(StorageConfigError):
        resolve_backend(tmp_path.as_uri(), storage_options={"k": "v"})
    with pytest.raises(StorageConfigError):
        resolve_backend("memory://", storage_options={"k": "v"})

    # Local path creates root directory and canonicalizes
    new_dir = tmp_path / "fresh_repo"
    b_local = resolve_backend(new_dir)
    assert new_dir.is_dir()
    assert b_local.root_uri == sanitize_uri(new_dir.resolve().as_uri())

    # Valid file:// URI
    b_file = resolve_backend(new_dir.as_uri())
    assert b_file.root_uri == b_local.root_uri

    # Invalid file:// URIs
    for bad_file in (
        "file://evil-host/share/repo",
        f"{new_dir.as_uri()}?query=1",
        f"{new_dir.as_uri()}#frag",
        "file:///tmp/a\x00b",
    ):
        with pytest.raises(InvalidPathError):
            resolve_backend(bad_file)


# @spec STOR-OPS-015, STOR-OPS-016, STOR-OPS-018, STOR-OPS-019, STOR-OPS-022, STOR-OPS-024
def test_resolve_backend_memory_injected_and_uri_sanitization(tmp_path):
    """Memory URIs get unique UUIDs; http/https/embedded creds rejected; sanitize works."""
    m1 = resolve_backend("memory://")
    m2 = resolve_backend("memory:///")
    assert m1.root_uri.startswith("memory://id-")
    assert m2.root_uri.startswith("memory://id-")
    assert m1.root_uri != m2.root_uri

    # Same injected MemoryStore gets stable UUID root_uri
    raw_mem = MemoryStore()
    w1 = resolve_backend(raw_mem)
    w2 = resolve_backend(raw_mem)
    assert w1.root_uri == w2.root_uri

    # Injected LocalStore
    raw_local = LocalStore(tmp_path, mkdir=True, automatic_cleanup=False)
    wl = resolve_backend(raw_local)
    assert wl.root_uri == sanitize_uri(tmp_path.resolve().as_uri())

    # Injected HTTPStore sanitizes URL
    http_store = HTTPStore("https://user:secret@example.com/repo/?sig=SECRET#frag")
    wh = resolve_backend(http_store)
    assert wh.root_uri == "https://example.com/repo"
    assert "secret" not in repr(wh).lower()

    # Default http/https/unknown schemes rejected
    for bad_scheme in ("http://example.com/r", "https://example.com/r", "ftp://host/r"):
        with pytest.raises(StorageConfigError):
            resolve_backend(bad_scheme)

    # Cloud URIs with embedded credentials/query/fragment rejected
    for bad_cloud in (
        "s3://ak:sk@bucket/prefix",
        "gs://bucket/prefix?sig=123",
        "az://acct/container#frag",
    ):
        with pytest.raises(StorageConfigError):
            resolve_backend(bad_cloud)

    # sanitize_uri & scrub_error_text
    assert sanitize_uri("s3://bucket/prefix/") == "s3://bucket/prefix"
    assert sanitize_uri("file:///") == "file:///"
    assert sanitize_uri("memory://") == "memory://"
    scrubbed = scrub_error_text(
        "GET https://ak:sk@host/obj?X-Amz-Signature=ABC&sig=XYZ Bearer tok123"
    )
    assert "sk" not in scrubbed
    assert "ABC" not in scrubbed
    assert "XYZ" not in scrubbed
    assert "tok123" not in scrubbed

    # __repr__ never stores or exposes storage_options
    assert repr(m1) == f"ObstoreBackend(root_uri={m1.root_uri!r})"
    assert not hasattr(m1, "storage_options")


# @spec STOR-OPS-030, STOR-OPS-031, STOR-OPS-032, STOR-OPS-033, STOR-OPS-034, STOR-OPS-035, STOR-OPS-036, STOR-OPS-037, STOR-OPS-038, STOR-OPS-039, STOR-OPS-040
def test_reads_streaming_open_reader_and_bounds(tmp_path):
    """Backend reads, max_bytes bounds, streaming chunks, and open_reader contracts."""
    for backend in (resolve_backend("memory://"), resolve_backend(tmp_path)):
        assert backend.exists("blobs/aa/bb") is False
        with pytest.raises(ObjectNotFoundError):
            backend.head("blobs/aa/bb")
        with pytest.raises(ObjectNotFoundError):
            backend.get_bytes("blobs/aa/bb")
        with pytest.raises(ObjectNotFoundError):
            with backend.get_stream("blobs/aa/bb"):
                pass
        with pytest.raises(ObjectNotFoundError):
            with backend.open_reader("blobs/aa/bb"):
                pass

        payload = b"0123456789abcdef"
        backend.put_if_absent("blobs/aa/bb", payload)
        assert backend.exists("blobs/aa/bb") is True

        resp = backend.get_bytes("blobs/aa/bb", max_bytes=len(payload))
        assert resp.data == payload
        assert resp.info.size == len(payload)

        with pytest.raises(ValueError):
            backend.get_bytes("blobs/aa/bb", max_bytes=0)
        with pytest.raises(PayloadTooLargeError):
            backend.get_bytes("blobs/aa/bb", max_bytes=4)

        with pytest.raises(ValueError):
            with backend.get_stream("blobs/aa/bb", chunk_size=0):
                pass
        with backend.get_stream("blobs/aa/bb", chunk_size=4) as chunks:
            collected = b"".join(chunks)
            assert collected == payload

        with pytest.raises(ValueError):
            with backend.open_reader("blobs/aa/bb", buffer_size=0):
                pass
        with pytest.raises(ValueError):
            with backend.open_reader("blobs/aa/bb", size=-1):
                pass

        with backend.open_reader("blobs/aa/bb", buffer_size=4) as fh:
            assert fh.writable() is False
            assert fh.readable() is True
            assert fh.seekable() is True
            assert fh.read(4) == b"0123"
            fh.seek(10)
            assert fh.read(6) == b"abcdef"

        # Explicit size smaller -> truncates at size
        with backend.open_reader("blobs/aa/bb", size=6) as fh:
            assert fh.read() == b"012345"

        # Explicit size larger -> StorageError at read time
        with pytest.raises(StorageError):
            with backend.open_reader("blobs/aa/bb", size=999) as fh:
                fh.read()


# @spec STOR-OPS-041, STOR-OPS-042
def test_local_symlink_guard(tmp_path):
    """LocalStore rejects symlinks inside root on operations and listings."""
    repo = tmp_path / "repo"
    outside = tmp_path / "secret.txt"
    outside.write_text("top-secret")

    backend = resolve_backend(repo)
    (repo / "blobs" / "aa").mkdir(parents=True)
    os.symlink(outside, repo / "blobs" / "aa" / "escape")

    with pytest.raises(InvalidPathError):
        backend.get_bytes("blobs/aa/escape")
    with pytest.raises(InvalidPathError):
        backend.head("blobs/aa/escape")
    with pytest.raises(InvalidPathError):
        list(backend.list_prefix("blobs"))


# @spec STOR-OPS-050, STOR-OPS-051, STOR-OPS-052, STOR-OPS-053, STOR-OPS-054, STOR-OPS-055, STOR-OPS-056, STOR-OPS-058
def test_listing_segment_boundaries_exclusion_and_deletion(tmp_path):
    """Listings respect segment boundaries, hide internal dirs, and delete safely."""
    for backend in (resolve_backend("memory://"), resolve_backend(tmp_path)):
        backend.put_if_absent("datasets/sales/head.json", b"{}")
        backend.put_if_absent("datasets/sales_2025/head.json", b"{}")
        backend.put_if_absent(f".kirin-probe/{'a' * 32}", b"probe")

        sales_only = [m.path for m in backend.list_prefix("datasets/sales")]
        assert sales_only == ["datasets/sales/head.json"]

        root_all = [m.path for m in backend.list_prefix("")]
        assert not any(p.startswith(".kirin-") for p in root_all)
        assert sorted(root_all) == [
            "datasets/sales/head.json",
            "datasets/sales_2025/head.json",
        ]

        lwd = backend.list_with_delimiter("")
        assert ".kirin-locks" not in lwd.common_prefixes
        assert ".kirin-probe" not in lwd.common_prefixes
        assert "datasets" in lwd.common_prefixes

        # Missing delete semantics
        backend.delete("blobs/ff/missing", missing_ok=True)
        with pytest.raises(ObjectNotFoundError):
            backend.delete("blobs/ff/missing", missing_ok=False)

        # delete_many validates upfront and handles mixed missing/present keys
        with pytest.raises(InvalidPathError):
            backend.delete_many(["datasets/sales/head.json", "../escape"])
        assert backend.exists("datasets/sales/head.json") is True

        backend.delete_many(
            ["datasets/sales/head.json", "blobs/ff/missing"], missing_ok=True
        )
        assert backend.exists("datasets/sales/head.json") is False

    # HTTPStore unsupported put_if_match -> StorageNotSupportedError
    http_backend = ObstoreBackend(HTTPStore("https://example.com"))
    with pytest.raises(StorageNotSupportedError):
        http_backend.put_if_match(
            "datasets/sales/head.json",
            b"{}",
            ObjectVersion(e_tag='"1"', version=None),
        )
