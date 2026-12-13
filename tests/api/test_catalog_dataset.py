"""Tests for Catalog, Dataset state machine, normalization, and concurrency."""

import inspect
import io
from datetime import timedelta

import pytest

from kirin import (
    CacheConfig,
    Catalog,
    CommitFileNotFoundError,
    CommitNotFoundError,
    ConcurrentCommitError,
    CorruptManifestError,
    Dataset,
    DatasetAlreadyExistsError,
    DatasetNotFoundError,
    DetachedHeadError,
    EmptyCommitError,
    FileAddition,
    InvalidPathError,
    LocalCache,
    PayloadTooLargeError,
)
from kirin.api.catalog import resolve_cache
from kirin.api.dataset import normalize_add_files
from kirin.storage.layout import commit_key


# @spec API-CAT-001, API-CAT-002, API-CAT-003, API-CAT-040, API-CAT-041, API-CAT-042
def test_resolve_cache_truth_table(tmp_path):
    """resolve_cache maps None/bool/CacheConfig/LocalCache and rejects other types."""
    assert resolve_cache(None, "file:///tmp/repo") is None
    assert resolve_cache(None, "memory://id-abc") is None
    assert resolve_cache(False, "s3://bucket/prefix") is None

    c_true = resolve_cache(True, "memory://id-abc")
    assert isinstance(c_true, LocalCache)

    cfg = CacheConfig(cache_dir=tmp_path / "cfg_cache")
    c_cfg = resolve_cache(cfg, "memory://id-abc")
    assert isinstance(c_cfg, LocalCache)
    assert c_cfg.cache_dir == (tmp_path / "cfg_cache").resolve()

    existing = LocalCache(CacheConfig(cache_dir=tmp_path / "shared_cache"))
    assert resolve_cache(existing, "memory://id-abc") is existing

    for bad in (1, 0, "yes", {}):
        with pytest.raises(TypeError):
            resolve_cache(bad, "memory://id-abc")  # type: ignore[arg-type]


# @spec API-CAT-004, API-CAT-005, API-CAT-006, API-CAT-044
def test_normalize_add_files_explicit_and_zero_magic(tmp_path):
    """normalize_add_files enforces strict types and rejects bare strings / TextIO."""
    assert normalize_add_files(None) == ()
    assert normalize_add_files([]) == ()
    assert normalize_add_files({}) == ()

    # Bare str/bytes, TextIO, non-str mapping key, and arbitrary ML objects rejected
    for bad in (
        "file.csv",
        b"bytes",
        {"a.txt": io.StringIO("text")},
        {123: b"bytes"},
        [object()],
        [FileAddition("a.txt", io.StringIO("text"))],  # type: ignore[arg-type]
    ):
        with pytest.raises(TypeError):
            normalize_add_files(bad)  # type: ignore[arg-type]

    # Empty basename rejected with InvalidPathError
    with pytest.raises(InvalidPathError):
        normalize_add_files(["/"])
    with pytest.raises(InvalidPathError):
        normalize_add_files([""])

    # Duplicate basenames from different directories rejected with InvalidPathError
    with pytest.raises(InvalidPathError, match="Duplicate basename"):
        normalize_add_files([tmp_path / "train/data.csv", tmp_path / "test/data.csv"])

    f1 = tmp_path / "raw.csv"
    f1.write_text("a,b\n1,2\n")

    # Mapping form converts str values to Path and keeps bytes / BinaryIO
    mapped = normalize_add_files(
        {
            "raw/data.csv": str(f1),
            "notes/info.bin": b"hello",
            "stream/s.bin": io.BytesIO(b"streamed"),
        }
    )
    assert len(mapped) == 3
    assert mapped[0].logical_path == "raw/data.csv"
    assert mapped[0].source == f1
    assert mapped[1].source == b"hello"

    # Sequence form uses Path.name
    seq = normalize_add_files([f1, FileAddition("nested/a.bin", b"1")])
    assert seq[0].logical_path == "raw.csv"
    assert seq[1].logical_path == "nested/a.bin"


# @spec API-CAT-010, API-CAT-011, API-CAT-012, API-CAT-013, API-CAT-014,
#       API-CAT-015, API-CAT-016, API-CAT-017, API-CAT-018, API-CAT-043
def test_catalog_api_constructors_crud_gc_and_no_provider_kwargs(tmp_path):
    """Catalog has no provider-specific kwargs, manages datasets, and runs GC."""
    for cls in (Catalog, Dataset):
        params = set(inspect.signature(cls.__init__).parameters.keys())
        for forbidden in (
            "aws_profile",
            "gcs_token",
            "gcs_project",
            "azure_account_name",
            "azure_account_key",
            "azure_connection_string",
        ):
            assert forbidden not in params

    assert not hasattr(Dataset, "gc")

    catalog = Catalog(tmp_path / "cat")
    assert repr(catalog) == f"Catalog(root_uri={catalog.root_uri!r})"
    assert catalog.cache is None  # default_cache_enabled False for local
    assert catalog.datasets() == []
    assert len(catalog) == 0
    assert "sales" not in catalog
    assert 123 not in catalog
    assert "../bad" not in catalog

    with pytest.raises(DatasetNotFoundError):
        catalog.get_dataset("sales")

    ds = catalog.create_dataset("sales", description="Monthly sales")
    assert ds.name == "sales"
    assert ds.description == "Monthly sales"
    assert ds.exists() is True
    # Seeded README is the first commit and the dataset's only file.
    assert ds.current_commit is not None
    assert ds.list_files() == ["README.md"]
    assert "Monthly sales" in ds.read_text("README.md")
    assert "sales" in catalog
    assert catalog.has_dataset("sales") is True
    assert catalog.datasets() == ["sales"]
    assert len(catalog) == 1

    with pytest.raises(DatasetAlreadyExistsError):
        catalog.create_dataset("sales", exist_ok=False)

    # get_dataset(create_if_missing=True) works cleanly
    ds2 = catalog.get_dataset("metrics", create_if_missing=True)
    assert ds2.exists() is True

    # Commit via ds, then reopen via catalog.get_dataset -> current_commit lazy-loads!
    r1 = ds.commit("initial", add_files={"raw/a.csv": b"1,2\n"})
    reopened = catalog.get_dataset("sales")
    assert reopened.current_commit is not None
    assert reopened.current_commit.hash == r1.manifest.hash
    assert reopened.read_text("raw/a.csv") == "1,2\n"

    # verify_cas & gc
    catalog.verify_cas()
    rep = catalog.gc(older_than=timedelta(0), dry_run=True)
    assert rep.dry_run is True

    catalog.delete_dataset("metrics")
    assert "metrics" not in catalog


# @spec API-CAT-020, API-CAT-021, API-CAT-022, API-CAT-023, API-CAT-024,
#       API-CAT-025, API-CAT-026, API-CAT-027, API-CAT-028, API-CAT-029,
#       API-CAT-030, API-CAT-031, API-CAT-032, API-CAT-033, API-CAT-034,
#       API-CAT-035, API-CAT-036, API-CAT-037, API-CAT-038
def test_dataset_state_machine_concurrency_and_detached_mode(tmp_path):
    """Dataset tracks attached/detached state, optimistic parent, and history scoping."""
    root = tmp_path / "repo"

    # Standalone Dataset does not write head.json on init; side-effect-free repr
    ds_new = Dataset(root, "orders")
    assert ds_new.exists() is False
    assert ds_new.is_detached is False
    assert ds_new.current_commit is None
    assert ds_new.files == {}
    assert ds_new.list_files() == []
    assert ds_new.has_file("a.txt") is False
    assert ds_new.get_file("a.txt") is None
    assert repr(ds_new) == (
        f"Dataset(name='orders', root_uri={ds_new.root_uri!r}, detached=False)"
    )

    with pytest.raises(CommitFileNotFoundError):
        ds_new.read_bytes("a.txt")
    with pytest.raises(CommitNotFoundError):
        ds_new.materialize(tmp_path / "mat")
    with pytest.raises(CommitNotFoundError):
        ds_new.local_files()
    with pytest.raises(DatasetNotFoundError):
        ds_new.history(limit=0)

    # First commit on standalone Dataset auto-creates head.json
    r1 = ds_new.commit("c1", add_files={"a.txt": b"v1"}, tags=["v1"])
    assert ds_new.exists() is True
    assert ds_new.current_commit is not None
    assert ds_new.current_commit.hash == r1.manifest.hash

    # Stale handle detection: open second handle at c1, advance first handle to c2
    cat = Catalog(root)
    stale_handle = cat.get_dataset("orders")
    r2 = ds_new.commit("c2", add_files={"b.txt": b"v2"}, tags=["v2"])
    with pytest.raises(ConcurrentCommitError):
        stale_handle.commit("stale write", add_files={"c.txt": b"v3"})

    # latest_commit() does NOT mutate checkout state; refresh() does
    assert stale_handle.current_commit is not None
    assert stale_handle.current_commit.hash == r1.manifest.hash
    assert stale_handle.latest_commit() is not None
    assert stale_handle.latest_commit().hash == r2.manifest.hash
    assert stale_handle.current_commit.hash == r1.manifest.hash  # unchanged!

    refreshed = stale_handle.refresh()
    assert refreshed is not None and refreshed.hash == r2.manifest.hash

    # update_description updates _observed_head and keeps current_commit working
    stale_handle.update_description("Order records")
    assert stale_handle.description == "Order records"
    assert stale_handle.current_commit.hash == r2.manifest.hash
    with pytest.raises(PayloadTooLargeError):
        stale_handle.update_description("x" * 70_000)

    # Detached checkout pins commit (even if latest), blocks commit & update_description,
    # and scopes history()/find_commits() to pinned commit!
    pinned = ds_new.checkout(r1.manifest.hash[:8])
    assert pinned is not None and pinned.hash == r1.manifest.hash
    assert ds_new.is_detached is True
    assert ds_new.current_commit.hash == r1.manifest.hash
    assert [c.hash for c in ds_new.history()] == [r1.manifest.hash]
    assert [c.hash for c in ds_new.find_commits()] == [r1.manifest.hash]

    with pytest.raises(DetachedHeadError):
        ds_new.commit("blocked", add_files={"x.txt": b"x"})
    with pytest.raises(DetachedHeadError):
        ds_new.update_description("blocked")

    # checkout(None) re-attaches cleanly
    reattached = ds_new.checkout()
    assert ds_new.is_detached is False
    assert reattached is not None and reattached.hash == r2.manifest.hash

    # get_commit, compare_commits, empty commit error
    assert ds_new.get_commit(r1.manifest.hash[:8]).hash == r1.manifest.hash
    diff = ds_new.compare_commits(r1.manifest.hash[:8], r2.manifest.hash[:8])
    assert list(diff.added_files.keys()) == ["b.txt"]
    with pytest.raises(EmptyCommitError):
        ds_new.commit("nothing")

    # Missing manifest referenced by live head.head -> CorruptManifestError
    cat.backend.delete(commit_key("orders", r2.manifest.hash))
    ds_corrupt = Dataset(root, "orders")
    with pytest.raises(CorruptManifestError):
        _ = ds_corrupt.current_commit
    with pytest.raises(CorruptManifestError):
        ds_corrupt.latest_commit()
    with pytest.raises(CorruptManifestError):
        ds_corrupt.checkout()


# @spec API-CAT-005
@pytest.mark.parametrize(
    "contents", ["# My dataset\n\nprose\n", "# CRLF\r\nfrom Windows\r\n", "nul\x00byte"]
)
def test_add_files_string_with_newline_is_contents_not_path_and_raises_type_error(
    tmp_path, contents
):
    """Text passed as str (not bytes) raises a TypeError naming the fix."""
    with pytest.raises(TypeError, match="encode"):
        normalize_add_files({"README.md": contents})
    # A legitimate single-line path still works.
    out = normalize_add_files({"notes.txt": str(tmp_path / "notes.txt")})
    assert out[0].source == tmp_path / "notes.txt"


# @spec ENG-CMT-028
def test_concurrent_commit_error_message_names_refresh():
    """ConcurrentCommitError tells the agent to refresh() before retrying."""
    catalog = Catalog("memory://")
    ds = catalog.create_dataset("race", seed_readme=False)
    ds.commit("c1", add_files={"a.txt": b"a"})
    stale = catalog.get_dataset("race")
    ds.commit("c2", add_files={"a.txt": b"b"})
    with pytest.raises(ConcurrentCommitError, match="refresh"):
        stale.commit("stale", add_files={"c.txt": b"c"})
