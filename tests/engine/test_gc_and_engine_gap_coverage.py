"""Coverage gap tests for GC fallback paths, engine edge cases, and head integrity.

Fail-closed GC tests use a DeleteRecordingBackend so 'nothing was deleted' is a
direct assertion, and back-date an eligible orphan so the assertion can fail.
"""

import errno
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

from kirin.engine.blobs import BlobStore, publish_temp_file
from kirin.engine.commits import CommitEngine
from kirin.engine.gc import GarbageCollector
from kirin.engine.types import FileAddition
from kirin.exceptions import (
    CorruptManifestError,
    ObjectNotFoundError,
    StorageAuthError,
    StorageNotSupportedError,
)
from kirin.storage.layout import blob_key, commit_key, head_key
from kirin.storage.obstore_backend import resolve_backend
from kirin.storage.types import ListDelimiterResult, ObjectInfo

LINKLESS_ERRNOS = [
    errno.EXDEV,
    errno.EPERM,
    errno.ENOTSUP,
    getattr(errno, "EOPNOTSUPP", errno.ENOTSUP),
]


class DeleteRecordingBackend:
    """Delegating wrapper that records delete calls and injects listing/probe faults."""

    def __init__(self, inner):
        self.inner = inner
        self.deleted: list[str] = []
        self.extra_datasets: tuple[str, ...] = ()
        self.extra_commit_keys: dict[str, list[ObjectInfo]] = {}
        self.backdated: dict[str, datetime] = {}
        self.probe_error: Exception | None = None
        self.skew: timedelta | None = None

    @property
    def root_uri(self):
        return self.inner.root_uri

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def put_if_absent(self, key, data, *, chunk_size=5 * 1024 * 1024):
        if str(key).startswith(".kirin-probe/") and self.probe_error is not None:
            raise self.probe_error
        return self.inner.put_if_absent(key, data, chunk_size=chunk_size)

    def head(self, key):
        return self.inner.head(key)

    def delete(self, key, *, missing_ok=True):
        self.deleted.append(key)
        return self.inner.delete(key, missing_ok=missing_ok)

    def delete_many(self, keys, *, missing_ok=True):
        self.deleted.extend(keys)
        return self.inner.delete_many(keys, missing_ok=missing_ok)

    def list_with_delimiter(self, prefix=""):
        res = self.inner.list_with_delimiter(prefix)
        if prefix == "datasets" and self.extra_datasets:
            return ListDelimiterResult(
                common_prefixes=tuple(
                    sorted(set(res.common_prefixes) | set(self.extra_datasets))
                ),
                objects=res.objects,
            )
        return res

    def list_prefix(self, prefix=""):
        for info in self.inner.list_prefix(prefix):
            if self.skew is not None and info.path.startswith("blobs/"):
                info = ObjectInfo(
                    path=info.path,
                    size=info.size,
                    last_modified=info.last_modified + self.skew,
                    version=info.version,
                )
            if info.path in self.backdated:
                info = ObjectInfo(
                    path=info.path,
                    size=info.size,
                    last_modified=self.backdated[info.path],
                    version=info.version,
                )
            yield info
        yield from self.extra_commit_keys.get(prefix or "", [])


def deleted_paths(backend: DeleteRecordingBackend) -> set[str]:
    """Recorded deletes excluding the GC's own ephemeral clock probe."""
    return {p for p in backend.deleted if not p.startswith(".kirin-probe/")}


# @spec ENG-GC-012, ENG-GC-013, ENG-GC-021
def test_gc_local_clock_fallback_and_invalid_dir_handling():
    """GC falls back to local clock on read-only probe and skips invalid dataset dirs."""
    backend = resolve_backend("memory://")
    engine = CommitEngine(backend)
    engine.commit("ds1", "c1", add_files=[FileAddition("a.txt", b"live")])

    wrapped = DeleteRecordingBackend(backend)
    wrapped.probe_error = StorageAuthError("read-only bucket")
    gc = GarbageCollector(wrapped, engine)

    rep = gc.collect(dry_run=True)
    assert rep.clock_source == "local_clock_fallback"
    assert rep.scanned_datasets == 1
    assert rep.live_blobs == 1

    # Same fallback for the other probe failure class
    wrapped.probe_error = StorageNotSupportedError("no conditional writes")
    assert gc.collect(dry_run=True).clock_source == "local_clock_fallback"

    # dry_run=False -> probe failure aborts. Plant an eligible orphan first so
    # 'nothing deleted' can actually fail if the abort regresses to fail-open.
    old_orphan = engine.blob_store.put_blob(b"old-orphan")
    wrapped.backdated[blob_key(old_orphan.hash)] = datetime.now(
        timezone.utc
    ) - timedelta(days=30)
    wrapped.deleted.clear()
    with pytest.raises((StorageAuthError, StorageNotSupportedError)):
        gc.collect(dry_run=False, older_than=timedelta(0))
    assert deleted_paths(wrapped) == set()
    assert backend.exists(blob_key(old_orphan.hash))

    # Invalid dataset directory names are skipped; only ds1 is scanned
    wrapped.probe_error = None
    wrapped.extra_datasets = ("datasets/INVALID", "datasets/con")
    assert gc.collect(dry_run=True).scanned_datasets == 1


# @spec ENG-GC-014
def test_gc_clock_skew_warns_but_keeps_cutoff_anchored():
    """Future-dated blobs trigger a skew warning without moving cutoff_time."""
    from loguru import logger

    backend = resolve_backend("memory://")
    engine = CommitEngine(backend)
    engine.commit("ds1", "c1", add_files=[FileAddition("a.txt", b"live")])
    orphan = engine.blob_store.put_blob(b"future-orphan")

    wrapped = DeleteRecordingBackend(backend)
    wrapped.skew = timedelta(days=365)
    gc = GarbageCollector(wrapped, engine)

    messages: list[str] = []
    sink = logger.add(lambda m: messages.append(str(m)), level="WARNING")
    try:
        rep = gc.collect(dry_run=True, older_than=timedelta(0))
    finally:
        logger.remove(sink)

    assert any("Clock skew" in m for m in messages)
    # cutoff stays anchored to the probe time, so the skewed blob is NOT
    # reported as an orphan (it looks 1 year in the future).
    assert orphan.hash not in rep.orphan_blobs
    assert orphan.hash in rep.skipped_grace_blobs


# @spec ENG-GC-010, ENG-GC-021
def test_gc_ignores_unrecognized_blob_and_commit_keys_never_deletes_them():
    """Junk keys under blobs/ and commits/ are skipped and survive a real sweep."""
    backend = resolve_backend("memory://")
    engine = CommitEngine(backend)
    engine.commit("ds1", "c1", add_files=[FileAddition("a.txt", b"live")])
    orphan = engine.blob_store.put_blob(b"true-orphan")

    junk_blob = "blobs/zz/not-a-hash"
    junk_commit = "datasets/ds1/commits/not-a-hash.json"
    backend.put_if_absent(junk_blob, b"junk")
    backend.put_if_absent(junk_commit, b"junk")

    wrapped = DeleteRecordingBackend(backend)
    gc = GarbageCollector(wrapped, engine)
    rep = gc.collect(dry_run=False, older_than=timedelta(0))

    # Two valid blob keys were listed (live + orphan); junk was filtered out.
    assert rep.scanned_blobs == 2
    assert orphan.hash in rep.orphan_blobs
    assert backend.exists(junk_blob)
    assert backend.exists(junk_commit)
    assert junk_blob not in deleted_paths(wrapped)
    assert junk_commit not in deleted_paths(wrapped)
    assert not backend.exists(blob_key(orphan.hash))
    # The clock probe must be cleaned up after a *successful* sweep too. Probe
    # keys are hidden from Kirin listings, so inspect the raw store directly.
    import obstore

    raw_paths = {
        m["path"] for batch in obstore.list(backend.store, None) for m in batch
    }
    assert not any(p.startswith(".kirin-probe/") for p in raw_paths)


# @spec ENG-GC-022
def test_gc_grace_window_unreadable_manifest_aborts_fail_closed():
    """GC aborts before deleting anything if a grace-window manifest fails verification.

    The orphan blob is back-dated so it *would* be deleted if the sweep
    proceeded; its survival therefore proves the abort, not grace protection.
    """
    backend = resolve_backend("memory://")
    engine = CommitEngine(backend)
    engine.commit("ds1", "c1", add_files=[FileAddition("a.txt", b"live")])
    orphan = engine.blob_store.put_blob(b"old-orphan")
    orphan_key = blob_key(orphan.hash)

    fake_hash = "b" * 64
    fake_key = commit_key("ds1", fake_hash)
    backend.put_if_absent(fake_key, b'{"format_version": 1, "garbage": true}')

    wrapped = DeleteRecordingBackend(backend)
    old = datetime.now(timezone.utc) - timedelta(days=30)
    wrapped.backdated[orphan_key] = old
    # Manifest is inside the grace window (recent) but unreadable.
    wrapped.backdated[fake_key] = datetime.now(timezone.utc)
    gc = GarbageCollector(wrapped, engine)

    with pytest.raises(CorruptManifestError):
        gc.collect(older_than=timedelta(hours=1), dry_run=False)
    assert deleted_paths(wrapped) == set()
    assert backend.exists(orphan_key)
    assert backend.exists(fake_key)


# @spec ENG-CMT-043
def test_head_pointing_to_missing_commit_raises_corrupt_manifest():
    """A live head.json referencing a deleted commit manifest raises CorruptManifestError."""
    backend = resolve_backend("memory://")
    engine = CommitEngine(backend)
    r1 = engine.commit("ds1", "c1", add_files=[FileAddition("a.txt", b"one")])
    head_before = backend.get_bytes(head_key("ds1")).data

    backend.delete(commit_key("ds1", r1.manifest.hash), missing_ok=False)

    with pytest.raises(CorruptManifestError):
        list(engine.iter_history("ds1"))
    with pytest.raises(CorruptManifestError):
        engine.commit(
            "ds1",
            "child of missing parent",
            add_files=[FileAddition("b.txt", b"two")],
        )
    # Failed commit left head untouched and published no new manifest.
    assert backend.get_bytes(head_key("ds1")).data == head_before
    assert not list(backend.list_prefix("datasets/ds1/commits"))


# @spec ENG-BLOB-038
@pytest.mark.parametrize("errno_val", LINKLESS_ERRNOS)
def test_publish_temp_file_fallback_on_linkless_filesystem(
    monkeypatch, tmp_path, errno_val
):
    """publish_temp_file falls back to os.replace on every link-less errno."""
    dest = tmp_path / "dest.bin"

    def fake_link(a, b):
        raise OSError(errno_val, "links unsupported")

    monkeypatch.setattr(os, "link", fake_link)

    src = tmp_path / "src.bin"
    src.write_bytes(b"payload")
    publish_temp_file(src, dest, overwrite=False)
    assert dest.read_bytes() == b"payload"
    assert not src.exists()

    # Fallback with an existing destination never clobbers it.
    src2 = tmp_path / "src2.bin"
    src2.write_bytes(b"second")
    with pytest.raises(FileExistsError):
        publish_temp_file(src2, dest, overwrite=False)
    assert dest.read_bytes() == b"payload"
    assert src2.exists()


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


# @spec ENG-CMT-030
def test_commit_cache_errors_never_fail_engine():
    """A CommitCache that raises on every call never breaks commit or read operations."""
    calls = {"get": 0, "put": 0}

    class ExplodingCache:
        def get_commit(self, *a, **k):
            calls["get"] += 1
            raise RuntimeError("cache read boom")

        def put_commit(self, *a, **k):
            calls["put"] += 1
            raise RuntimeError("cache write boom")

    backend = resolve_backend("memory://")
    engine = CommitEngine(backend, commit_cache=ExplodingCache())
    r1 = engine.commit("ds1", "c1", add_files=[FileAddition("a.txt", b"one")])
    assert engine.get_commit("ds1", r1.manifest.hash) == r1.manifest
    r2 = engine.commit(
        "ds1",
        "c2",
        add_files=[FileAddition("a.txt", b"one")],
        skip_if_no_changes=True,
    )
    assert r2.skipped is True
    # put_commit fires once per commit (2) plus once per cache-miss read (1);
    # get_commit fires once per non-skipped read plus once on the skip path.
    assert calls["get"] == 2
    assert calls["put"] == 3


# @spec ENG-CMT-023, ENG-CMT-027
def test_skip_if_no_changes_reports_dedup_counters(tmp_path):
    """skip_if_no_changes reports skipped=True and counters reflect Step 1 work."""
    backend = resolve_backend(tmp_path / "repo")
    engine = CommitEngine(backend)
    r1 = engine.commit(
        "ds",
        "c1",
        add_files=[FileAddition("a.txt", b"a"), FileAddition("b.txt", b"b")],
    )
    assert (r1.uploaded_blobs, r1.deduplicated_blobs) == (2, 0)

    r2 = engine.commit(
        "ds",
        "c2",
        add_files=[FileAddition("a.txt", b"a"), FileAddition("b.txt", b"b")],
        skip_if_no_changes=True,
    )
    assert r2.skipped is True
    assert (r2.uploaded_blobs, r2.deduplicated_blobs) == (0, 2)
    assert r2.head.commit_count == 1


# @spec STOR-OPS-016
def test_derive_store_uri_for_injected_cloud_stores():
    """Injected S3/GCS/Azure stores derive canonical sanitized root_uri values."""
    from obstore.store import AzureStore, GCSStore, S3Store

    azure_key = "MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMA=="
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
            "container", account_name="acct", access_key=azure_key, skip_signature=True
        )
    )
    assert az.root_uri == "az://acct/container"


# @spec STOR-OPS-059
def test_delete_many_missing_ok_false_is_all_or_nothing():
    """delete_many(missing_ok=False) raises before deleting anything if any key is absent."""
    backend = resolve_backend("memory://")
    backend.put_if_absent("datasets/d3/head.json", b"{}")
    backend.put_if_absent("datasets/d4/head.json", b"{}")

    with pytest.raises(ObjectNotFoundError):
        backend.delete_many(
            ["datasets/d3/head.json", "datasets/d9/head.json"], missing_ok=False
        )
    # Neither the present nor the missing key was touched.
    assert backend.exists("datasets/d3/head.json")
    assert backend.exists("datasets/d4/head.json")


# @spec STOR-OPS-056
def test_delete_many_per_key_fallback_when_bulk_delete_raises(monkeypatch):
    """When bulk delete raises NotFound, per-key deletes remove the rest and ignore missing."""
    import kirin.storage.obstore_backend as ob

    backend = resolve_backend("memory://")
    backend.put_if_absent("datasets/d1/head.json", b"{}")
    backend.put_if_absent("datasets/d2/head.json", b"{}")
    real_delete = ob.obstore.delete
    calls: list = []

    def flaky_bulk_delete(store, keys):
        calls.append(keys)
        if isinstance(keys, list) and len(keys) > 1:
            raise FileNotFoundError("batch contained a missing key")
        return real_delete(store, keys)

    monkeypatch.setattr(ob.obstore, "delete", flaky_bulk_delete)
    backend.delete_many(
        ["datasets/d1/head.json", "blobs/ff/missing", "datasets/d2/head.json"],
        missing_ok=True,
    )
    # The batch call raised, then every key was retried individually (including
    # the missing one, which must be ignored rather than propagated).
    assert calls[0] == [
        "datasets/d1/head.json",
        "blobs/ff/missing",
        "datasets/d2/head.json",
    ]
    assert all(isinstance(c, str) for c in calls[1:])
    assert set(calls[1:]) == {
        "datasets/d1/head.json",
        "blobs/ff/missing",
        "datasets/d2/head.json",
    }
    assert not backend.exists("datasets/d1/head.json")
    assert not backend.exists("datasets/d2/head.json")
