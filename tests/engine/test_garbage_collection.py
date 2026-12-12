"""Tests for catalog-scoped fail-closed GarbageCollector."""

from datetime import timedelta

import pytest

from kirin.engine.commits import CommitEngine
from kirin.engine.gc import GarbageCollector
from kirin.engine.types import FileAddition
from kirin.exceptions import (
    ConcurrentCommitError,
    CorruptManifestError,
    UnsupportedFormatError,
)
from kirin.storage.layout import blob_key, commit_key
from kirin.storage.obstore_backend import resolve_backend


# @spec ENG-GC-001, ENG-GC-002, ENG-GC-003, ENG-GC-004, ENG-GC-005, ENG-GC-006
def test_gc_input_validation_and_defaults():
    """GC validates argument types/bounds and defaults to dry_run=True."""
    backend = resolve_backend("memory://")
    gc = GarbageCollector(backend)

    with pytest.raises(TypeError):
        gc.collect(older_than=10)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        gc.collect(older_than=timedelta(seconds=-1))
    with pytest.raises(TypeError):
        gc.collect(dry_run="yes")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        gc.collect(delete_orphan_commits=1)  # type: ignore[arg-type]

    report = gc.collect()
    assert report.dry_run is True
    assert report.clock_source == "backend_probe"
    assert report.orphan_blobs == ()
    assert report.orphan_commits == ()


# @spec ENG-GC-010, ENG-GC-011, ENG-GC-021, ENG-GC-025, ENG-GC-030, ENG-GC-031,
#       ENG-GC-033
def test_gc_reclaims_orphans_respects_grace_and_protects_siblings():
    """GC preserves sibling datasets' blobs, respects grace window, deletes orphans."""
    backend = resolve_backend("memory://")
    engine = CommitEngine(backend)
    gc = GarbageCollector(backend, engine)

    shared_bytes = b"shared-across-datasets"
    orphan_bytes = b"will-be-orphaned"

    r_ds1 = engine.commit(
        "ds1", "init", add_files=[FileAddition("s.bin", shared_bytes)]
    )
    r_ds2 = engine.commit(
        "ds2",
        "init",
        add_files=[
            FileAddition("s.bin", shared_bytes),
            FileAddition("o.bin", orphan_bytes),
        ],
    )
    shared_hash = r_ds1.manifest.files["s.bin"].hash
    orphan_hash = r_ds2.manifest.files["o.bin"].hash

    # Delete ds2 -> orphan_bytes is now unreferenced, shared_bytes still used by ds1
    engine.delete_dataset("ds2")

    # Within 24h grace window: orphan_bytes is skipped_grace, NOT deleted
    r_grace = gc.collect(older_than=timedelta(hours=24), dry_run=False)
    assert orphan_hash in r_grace.skipped_grace_blobs
    assert r_grace.orphan_blobs == ()
    assert backend.exists(blob_key(orphan_hash)) is True

    # With older_than=0 and dry_run=True: reported but NOT deleted
    r_dry = gc.collect(older_than=timedelta(0), dry_run=True)
    assert r_dry.dry_run is True
    assert r_dry.orphan_blobs == (orphan_hash,)
    assert r_dry.reclaimable_bytes == len(orphan_bytes)
    assert backend.exists(blob_key(orphan_hash)) is True

    # With older_than=0 and dry_run=False: orphan deleted, sibling shared blob kept!
    r_live = gc.collect(older_than=timedelta(0), dry_run=False)
    assert r_live.dry_run is False
    assert r_live.orphan_blobs == (orphan_hash,)
    assert backend.exists(blob_key(orphan_hash)) is False
    assert backend.exists(blob_key(shared_hash)) is True


# @spec ENG-GC-020, ENG-GC-022, ENG-GC-023, ENG-GC-024, ENG-GC-032
def test_gc_fail_closed_orphan_commits_and_pre_delete_recheck():
    """GC aborts on corrupt/v2 manifests, handles delete_orphan_commits=False, rechecks."""
    backend = resolve_backend("memory://")
    engine = CommitEngine(backend)
    gc = GarbageCollector(backend, engine)

    r1 = engine.commit("ds1", "c1", add_files=[FileAddition("a.txt", b"live")])
    orphan_ref = engine.blob_store.put_blob(b"orphan-blob")

    # Plant an unsupported v2 orphan commit -> GC must abort with UnsupportedFormatError
    v2_hash = "1" * 64
    v2_key = commit_key("ds1", v2_hash)
    backend.put_if_absent(v2_key, b'{"format_version": 2}')
    with pytest.raises(UnsupportedFormatError):
        gc.collect(older_than=timedelta(0), dry_run=False)
    assert backend.exists(blob_key(orphan_ref.hash)) is True

    # Remove v2 commit and plant a corrupt orphan commit past cutoff
    backend.delete(v2_key)
    bad_hash = "2" * 64
    bad_key = commit_key("ds1", bad_hash)
    backend.put_if_absent(bad_key, b"{corrupt json")

    # With delete_orphan_commits=False, corrupt orphan commit is left intact
    rep_keep = gc.collect(
        older_than=timedelta(0), dry_run=False, delete_orphan_commits=False
    )
    assert rep_keep.orphan_commits == ()
    assert backend.exists(bad_key) is True

    # With delete_orphan_commits=True, corrupt orphan commit past cutoff is deleted
    rep_del = gc.collect(
        older_than=timedelta(0), dry_run=False, delete_orphan_commits=True
    )
    assert rep_del.orphan_commits == (bad_key,)
    assert backend.exists(bad_key) is False
    assert backend.exists(blob_key(r1.manifest.files["a.txt"].hash)) is True

    # Corrupt reachable head -> fail-closed abort, zero deletions
    extra_orphan = engine.blob_store.put_blob(b"safe-when-corrupt")
    backend.delete("datasets/ds1/head.json")
    backend.put_if_absent("datasets/ds1/head.json", b"{not valid json")
    with pytest.raises(CorruptManifestError):
        gc.collect(older_than=timedelta(0), dry_run=False)
    assert backend.exists(blob_key(extra_orphan.hash)) is True

    # Pre-delete recheck catches concurrent mutation before deleting anything
    b2 = resolve_backend("memory://")
    e2 = CommitEngine(b2)
    e2.commit("ds1", "c1", add_files=[FileAddition("a.txt", b"a")])
    orphan2 = e2.blob_store.put_blob(b"should-survive-race")

    orig_list_delim = b2.list_with_delimiter
    calls = {"n": 0}

    def mutating_list_delim(prefix: str = ""):
        calls["n"] += 1
        res = orig_list_delim(prefix)
        if calls["n"] == 2:
            # Concurrent writer commits between marking and pre-delete recheck
            e2.commit("ds1", "c2", add_files=[FileAddition("b.txt", b"b")])
        return res

    b2.list_with_delimiter = mutating_list_delim  # type: ignore[method-assign]
    gc2 = GarbageCollector(b2, e2)
    with pytest.raises(ConcurrentCommitError):
        gc2.collect(older_than=timedelta(0), dry_run=False)
    assert b2.exists(blob_key(orphan2.hash)) is True
