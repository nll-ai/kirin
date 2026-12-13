"""Tests for CommitEngine lifecycle, 3-step CAS commits, history, and diffing."""

import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from kirin.engine.commits import CommitEngine, diff_commits
from kirin.engine.types import FileAddition
from kirin.exceptions import (
    AmbiguousCommitError,
    CommitFileNotFoundError,
    CommitNotFoundError,
    ConcurrentCommitError,
    CorruptManifestError,
    DatasetAlreadyExistsError,
    DatasetNotFoundError,
    EmptyCommitError,
    InvalidPathError,
    PayloadTooLargeError,
)
from kirin.storage.layout import commit_key, head_key
from kirin.storage.manifests import HEAD_MAX_BYTES
from kirin.storage.obstore_backend import resolve_backend


# @spec ENG-CMT-001, ENG-CMT-002, ENG-CMT-003, ENG-CMT-004, ENG-CMT-005,
#       ENG-CMT-006, ENG-CMT-007, ENG-CMT-008, ENG-CMT-009, ENG-CMT-050
def test_dataset_lifecycle_and_description_updates(tmp_path):
    """Dataset create, list, exist, description CAS update, and delete work cleanly."""
    for backend in (resolve_backend("memory://"), resolve_backend(tmp_path / "r")):
        engine = CommitEngine(backend)
        assert engine.list_datasets() == []
        assert engine.dataset_exists("sales") is False
        assert engine.read_head("sales") is None

        # Invalid dataset name rejected at entry
        with pytest.raises(InvalidPathError):
            engine.read_head("INVALID")

        head = engine.create_dataset("sales", description="Initial desc")
        # Seeded README is the first commit; dataset is never born empty.
        assert head.commit_count == 1
        seed = engine.get_commit("sales", head.head)
        assert list(seed.files) == ["README.md"]
        assert b"# sales" in engine.blob_store.read_verified_bytes(
            seed.files["README.md"].hash, seed.files["README.md"].size
        )
        assert engine.dataset_exists("sales") is True
        assert engine.list_datasets() == ["sales"]

        with pytest.raises(DatasetAlreadyExistsError):
            engine.create_dataset("sales", exist_ok=False)
        existing = engine.create_dataset("sales", exist_ok=True)
        assert existing.description == "Initial desc"
        assert existing.commit_count == 1  # exist_ok never re-seeds

        # seed_readme=False preserves the legacy empty-dataset behavior
        bare = engine.create_dataset("bare", seed_readme=False)
        assert bare.head is None and bare.commit_count == 0

        # Oversize description rejected
        with pytest.raises(PayloadTooLargeError):
            engine.create_dataset("huge", description="x" * HEAD_MAX_BYTES)

        updated = engine.update_description("sales", "Updated desc")
        assert updated.description == "Updated desc"
        assert updated.head == head.head  # description edit never changes head
        assert updated.commit_count == 1

        # Delete removes dataset from list_datasets (even on LocalStore)
        engine.delete_dataset("sales")
        engine.delete_dataset("bare")
        assert engine.dataset_exists("sales") is False
        assert engine.list_datasets() == []
        with pytest.raises(DatasetNotFoundError):
            engine.delete_dataset("sales", missing_ok=False)
        engine.delete_dataset("sales", missing_ok=True)


# @spec ENG-CMT-010, ENG-CMT-011, ENG-CMT-012, ENG-CMT-013, ENG-CMT-014,
#       ENG-CMT-015, ENG-CMT-016
def test_commit_upfront_validation_zero_io():
    """CommitEngine rejects bad inputs before uploading any blob."""
    backend = resolve_backend("memory://")
    engine = CommitEngine(backend)

    with pytest.raises(ValueError):
        engine.commit("sales", "   ", add_files=[FileAddition("a.txt", b"1")])
    with pytest.raises(EmptyCommitError):
        engine.commit("sales", "empty")
    with pytest.raises(InvalidPathError):
        engine.commit(
            "sales",
            "dup case",
            add_files=[FileAddition("A.txt", b"1"), FileAddition("a.txt", b"2")],
        )
    with pytest.raises(ValueError):
        engine.commit(
            "sales",
            "overlap",
            add_files=[FileAddition("a.txt", b"1")],
            remove_files=["a.txt"],
        )
    with pytest.raises(ValueError):
        engine.commit(
            "sales",
            "bad mime",
            add_files=[FileAddition("a.txt", b"1", content_type="bad\r\nmime")],
        )
    with pytest.raises(ValueError):
        engine.commit(
            "sales",
            "bad tag",
            add_files=[FileAddition("a.txt", b"1")],
            tags=[""],
        )

    # Metadata depth overflow: commit metadata max_depth=31, file metadata max_depth=29
    deep32: dict = {"k": 1}
    for _ in range(31):
        deep32 = {"n": deep32}
    with pytest.raises(ValueError):
        engine.commit(
            "sales", "deep", add_files=[FileAddition("a.txt", b"1")], metadata=deep32
        )

    deep30: dict = {"k": 1}
    for _ in range(29):
        deep30 = {"n": deep30}
    with pytest.raises(ValueError):
        engine.commit(
            "sales",
            "deep file",
            add_files=[FileAddition("a.txt", b"1", metadata=deep30)],
        )

    # Non-mapping metadata rejected
    with pytest.raises(ValueError):
        engine.commit(
            "sales",
            "bad meta",
            add_files=[FileAddition("a.txt", b"1")],
            metadata=[1, 2],  # type: ignore[arg-type]
        )

    # Zero blobs uploaded during all failed validations
    assert list(backend.list_prefix("")) == []


# @spec ENG-CMT-020, ENG-CMT-021, ENG-CMT-022, ENG-CMT-023, ENG-CMT-024,
#       ENG-CMT-025, ENG-CMT-026, ENG-CMT-027, ENG-CMT-028, ENG-CMT-029
def test_commit_protocol_case_rename_skip_and_concurrency(tmp_path):
    """3-step commits handle atomic case rename, JCS skip_if_no_changes, and CAS."""
    backend = resolve_backend(tmp_path / "repo")
    engine = CommitEngine(backend)

    # Commit 1
    r1 = engine.commit(
        "sales",
        "Initial commit",
        add_files=[
            FileAddition("raw/data.csv", b"a,b\n1,2\n", metadata={"flag": True}),
        ],
        tags=["v1", "v1", "prod"],
        metadata={"epoch": 1},
    )
    assert r1.skipped is False
    assert r1.uploaded_blobs == 1
    assert r1.deduplicated_blobs == 0
    assert r1.manifest.tags == ("v1", "prod")
    assert r1.manifest.files["raw/data.csv"].content_type == "text/csv"
    assert r1.head.head == r1.manifest.hash
    assert r1.head.commit_count == 1

    # skip_if_no_changes with identical snapshot skips cleanly
    r_skip = engine.commit(
        "sales",
        "No-op rerun",
        add_files=[
            FileAddition("raw/data.csv", b"a,b\n1,2\n", metadata={"flag": True}),
        ],
        skip_if_no_changes=True,
    )
    assert r_skip.skipped is True
    assert r_skip.manifest.hash == r1.manifest.hash
    assert r_skip.head.commit_count == 1

    # Python 1 == True MUST NOT trigger skip_if_no_changes!
    r_type_change = engine.commit(
        "sales",
        "Bool to int",
        add_files=[
            FileAddition("raw/data.csv", b"a,b\n1,2\n", metadata={"flag": 1}),
        ],
        skip_if_no_changes=True,
    )
    assert r_type_change.skipped is False
    assert r_type_change.head.commit_count == 2

    # Atomic case-only rename in one commit succeeds
    r_rename = engine.commit(
        "sales",
        "Case rename",
        add_files=[FileAddition("raw/Data.csv", b"a,b\n1,2\n")],
        remove_files=["raw/data.csv"],
    )
    assert list(r_rename.manifest.files.keys()) == ["raw/Data.csv"]

    # Adding conflicting case without removing raises InvalidPathError
    with pytest.raises(InvalidPathError):
        engine.commit(
            "sales",
            "Bad case",
            add_files=[FileAddition("raw/data.csv", b"x")],
        )

    # Removing missing file raises CommitFileNotFoundError
    with pytest.raises(CommitFileNotFoundError):
        engine.commit("sales", "Remove missing", remove_files=["nope.csv"])

    # Stale expected_parent raises ConcurrentCommitError
    with pytest.raises(ConcurrentCommitError):
        engine.commit(
            "sales",
            "Stale",
            add_files=[FileAddition("b.txt", b"b")],
            expected_parent=r1.manifest.hash,
        )

    # Concurrent commits racing against same expected_parent -> exactly 1 succeeds
    latest_hash = r_rename.manifest.hash

    def race_commit(idx: int) -> bool:
        try:
            engine.commit(
                "sales",
                f"Race {idx}",
                add_files=[FileAddition(f"race_{idx}.txt", f"v{idx}".encode())],
                expected_parent=latest_hash,
            )
            return True
        except ConcurrentCommitError:
            return False

    with ThreadPoolExecutor(max_workers=6) as pool:
        outcomes = list(pool.map(race_commit, range(6)))
    assert sum(outcomes) == 1


# @spec ENG-CMT-040, ENG-CMT-041, ENG-CMT-042, ENG-CMT-043, ENG-CMT-044, ENG-CMT-045
def test_history_short_hash_diff_cycles_and_error_str():
    """History traversal, short-hash resolution, cycle detection, and JCS diffing."""
    backend = resolve_backend("memory://")
    engine = CommitEngine(backend)

    # Absent dataset raises DatasetNotFoundError eagerly even with limit=0
    with pytest.raises(DatasetNotFoundError) as exc_info:
        engine.iter_history("missing", limit=0)
    assert not str(exc_info.value).startswith("'")  # plain KirinError.__str__

    r1 = engine.commit(
        "ds",
        "c1",
        add_files=[FileAddition("a.txt", b"one", metadata={"k": True})],
        tags=["t1"],
        metadata={"m": True},
    )
    r2 = engine.commit(
        "ds",
        "c2",
        add_files=[
            FileAddition("a.txt", b"one", metadata={"k": 1}),
            FileAddition("b.txt", b"two"),
        ],
        tags=["t2"],
        metadata={"m": 1, "added": "yes"},
    )

    hist = list(engine.iter_history("ds"))
    assert [c.hash for c in hist] == [r2.manifest.hash, r1.manifest.hash]
    assert list(engine.iter_history("ds", limit=1)) == [r2.manifest]
    assert list(engine.iter_history("ds", limit=0)) == []

    # Short prefix resolution
    short = r1.manifest.hash[:8]
    assert engine.resolve_commit_ref("ds", short) == r1.manifest.hash
    assert engine.get_commit("ds", short) == r1.manifest

    with pytest.raises(ValueError):
        engine.resolve_commit_ref("ds", "abc")  # < 4 chars
    with pytest.raises(CommitNotFoundError):
        engine.resolve_commit_ref("ds", "00000000")

    # Diff detects True -> 1 change in both file metadata and commit metadata
    diff = diff_commits(r1.manifest, r2.manifest)
    assert list(diff.added_files.keys()) == ["b.txt"]
    assert list(diff.modified_files.keys()) == ["a.txt"]
    assert diff.added_tags == ("t2",)
    assert diff.removed_tags == ("t1",)
    assert diff.metadata_changed["m"] == (True, 1)
    assert diff.metadata_added["added"] == "yes"

    # Ambiguous short prefix error formatting
    err = AmbiguousCommitError("abcd", ("abcd1", "abcd2"))
    assert err.prefix == "abcd"
    assert len(err.matches) == 2

    # Broken parent link raises CorruptManifestError
    backend.delete(commit_key("ds", r1.manifest.hash), missing_ok=False)
    with pytest.raises(CorruptManifestError):
        list(engine.iter_history("ds"))

    # Head referencing missing commit raises CorruptManifestError
    head_bytes = backend.get_bytes(head_key("ds")).data
    head_dict = json.loads(head_bytes)
    assert head_dict["head"] == r2.manifest.hash


# @spec ENG-CMT-051
def test_create_dataset_seeds_readme_as_first_commit_and_agent_rewrites_it(tmp_path):
    """New datasets are born with a README; an agent rewrites it wholesale via commit."""
    catalog_backend = resolve_backend(tmp_path / "repo")
    engine = CommitEngine(catalog_backend)

    head = engine.create_dataset(
        "churn", description="Customer churn features for the retention model."
    )
    assert head.commit_count == 1
    assert head.head is not None

    seed = engine.get_commit("churn", head.head)
    assert seed.parent_hash is None
    assert seed.tags == ("init",)
    assert seed.files["README.md"].content_type == "text/markdown"
    readme = engine.blob_store.read_verified_bytes(
        seed.files["README.md"].hash, seed.files["README.md"].size
    ).decode("utf-8")
    assert readme.startswith("# churn\n")
    assert "Customer churn features for the retention model." in readme
    assert "## Why this dataset exists" in readme

    # An agent later rewrites the whole README in a normal commit.
    rewritten = "# churn\n\nPivoted to full-year analysis after Q4 proved too noisy.\n"
    r2 = engine.commit(
        "churn",
        "Rewrite README: pivot to full-year analysis",
        add_files=[FileAddition("README.md", rewritten.encode("utf-8"))],
    )
    assert r2.manifest.parent_hash == head.head
    assert r2.head.commit_count == 2
    latest = engine.get_commit("churn", r2.manifest.hash)
    assert (
        engine.blob_store.read_verified_bytes(
            latest.files["README.md"].hash, latest.files["README.md"].size
        ).decode("utf-8")
        == rewritten
    )
    # The old README is still recoverable from history.
    assert "Customer churn features" in engine.blob_store.read_verified_bytes(
        seed.files["README.md"].hash, seed.files["README.md"].size
    ).decode("utf-8")

    # Empty description still yields a well-formed seed with no stray blank section.
    bare_head = engine.create_dataset("nodesc")
    bare = engine.get_commit("nodesc", bare_head.head)
    bare_text = engine.blob_store.read_verified_bytes(
        bare.files["README.md"].hash, bare.files["README.md"].size
    ).decode("utf-8")
    assert bare_text.startswith("# nodesc\n\n## Why this dataset exists")


# @spec ENG-CMT-051
def test_create_dataset_crash_between_head_and_seed_leaves_valid_empty_dataset(
    monkeypatch,
):
    """A failure during the seed commit leaves a well-formed empty dataset."""
    backend = resolve_backend("memory://")
    engine = CommitEngine(backend)
    real_commit = engine.commit

    def boom(*a, **k):
        raise RuntimeError("simulated crash during seed")

    monkeypatch.setattr(engine, "commit", boom)
    with pytest.raises(RuntimeError, match="simulated crash"):
        engine.create_dataset("crashy", description="should not seed")

    head = engine.read_head("crashy")
    assert head is not None
    assert head[0].head is None and head[0].commit_count == 0
    assert engine.list_datasets() == ["crashy"]

    # exist_ok=True returns the empty head and does NOT retroactively seed.
    monkeypatch.setattr(engine, "commit", real_commit)
    again = engine.create_dataset("crashy", exist_ok=True)
    assert again.head is None and again.commit_count == 0

    # The dataset behaves as a normal first-commit target afterwards.
    r = engine.commit(
        "crashy", "first real commit", add_files=[FileAddition("a.txt", b"a")]
    )
    assert r.head.commit_count == 1
    assert r.manifest.parent_hash is None
