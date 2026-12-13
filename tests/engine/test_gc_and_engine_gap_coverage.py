"""Coverage gap tests for GC fallback paths, engine edge cases, and head integrity."""

import os
import sys
from datetime import timedelta

import pytest

from kirin.engine.blobs import BlobStore, publish_temp_file
from kirin.engine.commits import CommitEngine
from kirin.engine.gc import GarbageCollector
from kirin.engine.types import FileAddition
from kirin.exceptions import (
    CorruptManifestError,
    IntegrityError,
    ObjectNotFoundError,
    StorageAuthError,
    UnsupportedFormatError,
)
from kirin.storage.layout import blob_key, commit_key, head_key
from kirin.storage.obstore_backend import resolve_backend
from kirin.storage.types import ObjectInfo, ObjectVersion


class WrappedBackend:
    """Delegating backend wrapper allowing tests to inject list results and probe failures."""

    def __init__(self, inner):
        self.inner = inner
        self.extra_datasets = ()
        self.extra_commit_keys: dict[str, list[str]] = {}
        self.probe_error: Exception | None = None

    @property
    def root_uri(self):
        return self.inner.root_uri

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def put_if_absent(self, key, data, *, chunk_size=5 * 1024 * 1024):
        if str(key).startswith(".kirin-probe/") and self.probe_error is not None:
            raise self.probe_error
        return self.inner.put_if_absent(key, data, chunk_size=chunk_size)

    def list_with_delimiter(self, prefix=""):
        res = self.inner.list_with_delimiter(prefix)
        if prefix == "datasets" and self.extra_datasets:
            merged = tuple(sorted(set(res.common_prefixes) | set(self.extra_datasets)))
            from kirin.storage.types import ListDelimiterResult

            return ListDelimiterResult(common_prefixes=merged, objects=res.objects)
        return res

    def list_prefix(self, prefix=""):
        yield from self.inner.list_prefix(prefix)
        for extra in self.extra_commit_keys.get(prefix or "", []):
            yield ObjectInfo(
                path=extra,
                size=10,
                last_modified=self.inner.head("datasets/ds1/head.json").last_modified,
                version=ObjectVersion(e_tag='"x"', version=None),
            )


# @spec ENG-GC-012, ENG-GC-013, ENG-GC-014, ENG-GC-021
def test_gc_local_clock_fallback_skew_and_invalid_dir_handling():
    """GC falls back to local clock on read-only probe, warns on skew, skips junk dirs."""
    backend = resolve_backend("memory://")
    engine = CommitEngine(backend)
    engine.commit("ds1", "c1", add_files=[FileAddition("a.txt", b"live")])

    wrapped = WrappedBackend(backend)
    wrapped.probe_error = StorageAuthError("read-only bucket")
    gc = GarbageCollector(wrapped, engine)

    # dry_run=True -> local_clock_fallback
    rep = gc.collect(dry_run=True)
    assert rep.clock_source == "local_clock_fallback"
    assert rep.scanned_datasets == 1
    assert rep.live_blobs == 1

    # dry_run=False -> probe failure aborts without deleting
    with pytest.raises(StorageAuthError):
        gc.collect(dry_run=False, older_than=timedelta(0))

    # Invalid dataset directory names under datasets/ are skipped with a warning
    wrapped.probe_error = None
    wrapped.extra_datasets = ("datasets/INVALID", "datasets/con")
    rep2 = gc.collect(dry_run=True)
    assert rep2.scanned_datasets == 1  # only ds1 counted

    # Unrecognized blob key under blobs/ is ignored and never deleted
    backend.put_if_absent("blobs/zz/not-a-hash", b"junk")
    rep3 = gc.collect(dry_run=True, older_than=timedelta(0))
    assert all(not h.startswith("zz") for h in rep3.orphan_blobs)
    assert backend.exists("blobs/zz/not-a-hash")


# @spec ENG-GC-022
def test_gc_grace_window_unreadable_manifest_aborts_fail_closed():
    """GC aborts without deleting anything if a grace-window manifest cannot be verified."""
    backend = resolve_backend("memory://")
    engine = CommitEngine(backend)
    fake_commit = engine.commit("ds1", "c1", add_files=[FileAddition("a.txt", b"live")])
    assert fake_commit.manifest.hash
    orphan = engine.blob_store.put_blob(b"orphan-grace-test")

    # Plant an unreachable manifest whose last_modified is INSIDE the grace window
    # (i.e., newer than cutoff) but which fails verification.
    fake_hash = "b" * 64
    fake_key = commit_key("ds1", fake_hash)
    backend.put_if_absent(fake_key, b'{"format_version": 1, "garbage": true}')

    gc = GarbageCollector(backend, engine)
    # With a 24h grace window the fake manifest is "inside grace" -> must abort
    with pytest.raises((CorruptManifestError, IntegrityError, UnsupportedFormatError)):
        gc.collect(older_than=timedelta(hours=24), dry_run=False)
    # Nothing was deleted (fail closed)
    assert backend.exists(blob_key(orphan.hash))
    assert backend.exists(fake_key)


# @spec ENG-CMT-043
def test_head_pointing_to_missing_commit_raises_corrupt_manifest():
    """A live head.json referencing a deleted commit manifest raises CorruptManifestError."""
    backend = resolve_backend("memory://")
    engine = CommitEngine(backend)
    r1 = engine.commit("ds1", "c1", add_files=[FileAddition("a.txt", b"one")])

    backend.delete(commit_key("ds1", r1.manifest.hash), missing_ok=False)
    assert backend.get_bytes(head_key("ds1")).data  # head still exists

    with pytest.raises(CorruptManifestError):
        list(engine.iter_history("ds1"))
    with pytest.raises(CorruptManifestError):
        engine.commit(
            "ds1",
            "child of missing parent",
            add_files=[FileAddition("b.txt", b"two")],
        )


# @spec ENG-BLOB-038
def test_publish_temp_file_hardlink_fallback_on_linkless_path(monkeypatch, tmp_path):
    """publish_temp_file falls back to os.replace when hardlinks are unsupported."""
    src = tmp_path / "src.bin"
    src.write_bytes(b"payload")
    dest = tmp_path / "dest.bin"

    real_link = os.link

    def fake_link(a, b):
        import errno

        raise OSError(errno.ENOTSUP, "Operation not supported")

    monkeypatch.setattr(os, "link", fake_link)
    publish_temp_file(src, dest, overwrite=False)
    assert dest.read_bytes() == b"payload"
    assert not src.exists()  # replace moved the temp file

    # When fallback fires but dest already exists -> FileExistsError (no clobber)
    src2 = tmp_path / "src2.bin"
    src2.write_bytes(b"second")
    with pytest.raises(FileExistsError):
        publish_temp_file(src2, dest, overwrite=False)
    assert dest.read_bytes() == b"payload"
    assert src2.exists()
    assert real_link  # keep reference for clarity


# @spec ENG-BLOB-015
def test_put_blob_permission_error_propagates(tmp_path):
    """put_blob on an unreadable file surfaces PermissionError (not a hang or silent skip)."""
    if sys.platform == "win32" or os.geteuid() == 0:
        pytest.skip("permission bits not enforced for root/Windows")
    locked = tmp_path / "locked.bin"
    locked.write_bytes(b"secret")
    locked.chmod(0o000)
    try:
        with pytest.raises(PermissionError):
            BlobStore(resolve_backend("memory://")).put_blob(locked)
    finally:
        locked.chmod(0o600)


# @spec ENG-CMT-030, ENG-CMT-041
def test_commit_cache_errors_never_fail_engine(tmp_path):
    """A failing CommitCache (raising get/put) never breaks commit or read operations."""
    from kirin.engine.types import GCReport  # noqa: F401

    class ExplodingCache:
        def get_commit(self, *a, **k):
            raise RuntimeError("cache read boom")

        def put_commit(self, *a, **k):
            raise RuntimeError("cache write boom")

    backend = resolve_backend("memory://")
    engine = CommitEngine(backend, commit_cache=ExplodingCache())  # type: ignore[arg-type]
    r1 = engine.commit("ds1", "c1", add_files=[FileAddition("a.txt", b"one")])
    assert engine.get_commit("ds1", r1.manifest.hash) == r1.manifest
    r2 = engine.commit(
        "ds1",
        "c2",
        add_files=[FileAddition("a.txt", b"one")],
        skip_if_no_changes=True,
    )
    assert r2.skipped is True


# @spec STOR-OPS-016
def test_derive_store_uri_for_injected_cloud_stores():
    """Injected S3/GCS/Azure stores derive canonical sanitized root_uri values."""
    from obstore.store import AzureStore, GCSStore, S3Store

    from kirin.storage.obstore_backend import resolve_backend

    s3 = resolve_backend(
        S3Store(
            "my-bucket",
            region="us-east-1",
            access_key_id="AK",
            secret_access_key="SK",
            skip_signature=True,
        )
    )
    assert s3.root_uri == "s3://my-bucket"

    gcs = resolve_backend(GCSStore("gcs-bucket", skip_signature=True))
    assert gcs.root_uri == "gs://gcs-bucket"

    az = resolve_backend(
        AzureStore(
            "container",
            account_name="acct",
            access_key="MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMA==",
            skip_signature=True,
        )
    )
    assert az.root_uri == "az://acct/container"


# @spec STOR-OPS-056
def test_delete_many_per_key_fallback_keeps_other_keys(tmp_path):
    """delete_many falls back to per-key deletes and ignores only missing keys."""
    backend = resolve_backend("memory://")
    backend.put_if_absent("datasets/d1/head.json", b"{}")
    backend.put_if_absent("datasets/d2/head.json", b"{}")
    # Memory store silently ignores missing keys on bulk delete
    backend.delete_many(
        ["datasets/d1/head.json", "blobs/ff/missing", "datasets/d2/head.json"],
        missing_ok=True,
    )
    assert not backend.exists("datasets/d1/head.json")
    assert not backend.exists("datasets/d2/head.json")

    # missing_ok=False on a genuinely absent key surfaces ObjectNotFoundError
    # (memory:// bulk delete is silent, so the backend pre-checks with head()).
    backend.put_if_absent("datasets/d3/head.json", b"{}")
    with pytest.raises(ObjectNotFoundError):
        backend.delete_many(["datasets/d9/head.json"], missing_ok=False)
    assert backend.exists("datasets/d3/head.json")


def test_gc_skip_if_no_changes_and_dedup_counters(tmp_path):
    """skip_if_no_changes reports skipped=True and counters reflect Step 1 work."""
    backend = resolve_backend(tmp_path / "repo")
    engine = CommitEngine(backend)
    r1 = engine.commit(
        "ds", "c1", add_files=[FileAddition("a.txt", b"a"), FileAddition("b.txt", b"b")]
    )
    assert r1.uploaded_blobs == 2
    assert r1.deduplicated_blobs == 0

    r2 = engine.commit(
        "ds",
        "c2",
        add_files=[FileAddition("a.txt", b"a"), FileAddition("b.txt", b"b")],
        skip_if_no_changes=True,
    )
    assert r2.skipped is True
    assert r2.deduplicated_blobs == 2
    assert r2.head.commit_count == 1
