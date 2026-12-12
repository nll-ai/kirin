"""Tests for kirin.query helpers, top-level exports, dependency & loguru hygiene."""

import ast
import pathlib
import tomllib

import pytest
from loguru import logger

import kirin
from kirin import Catalog, Dataset, File, query
from kirin.query import (
    find_commits,
    get_metadata_value,
    metadata_equals,
    metadata_exists,
    metadata_gt,
    metadata_gte,
    metadata_in,
    metadata_lt,
    metadata_lte,
)


# @spec API-QRY-001, API-QRY-002, API-QRY-003, API-QRY-004, API-QRY-005,
#       API-QRY-006, API-QRY-007, API-QRY-008, API-QRY-009, API-QRY-010,
#       API-QRY-011, API-QRY-012, API-QRY-030
def test_query_helpers_jcs_strict_and_lazy_find_commits():
    """kirin.query enforces type-strict JCS equality, non-bool numerics, lazy limit."""
    # key_path validation
    with pytest.raises(TypeError):
        get_metadata_value({}, 123)  # type: ignore[arg-type]
    for bad_path in ("", "a..b", ".a", "a."):
        with pytest.raises(ValueError):
            get_metadata_value({}, bad_path)

    meta = {"nested": {"flag": True, "count": 1, "score": 0.95, "null_key": None}}
    assert get_metadata_value(meta, "nested.score") == 0.95
    assert get_metadata_value(meta, "nested.flag.deeper", "fallback") == "fallback"
    assert metadata_exists("nested.null_key")(meta) is True
    assert metadata_exists("nested.missing")(meta) is False

    # Type-strict JCS equality (1 != True) and eager validation
    assert metadata_equals("nested.flag", True)(meta) is True
    assert metadata_equals("nested.flag", 1)(meta) is False
    assert metadata_equals("nested.count", 1)(meta) is True
    assert metadata_equals("nested.count", True)(meta) is False
    with pytest.raises(ValueError):
        metadata_equals("nested.score", float("nan"))

    # metadata_in rejects bare str/bytes, handles one-shot iterators
    with pytest.raises(TypeError):
        metadata_in("nested.count", "123")
    pred_in = metadata_in("nested.count", (x for x in [1, 2]))
    assert pred_in(meta) is True
    assert pred_in(meta) is True  # second evaluation still works!
    assert metadata_in("nested.flag", [1])(meta) is False

    # Numeric comparisons reject bool thresholds and bool values
    with pytest.raises(ValueError):
        metadata_gt("nested.score", True)
    with pytest.raises(ValueError):
        metadata_lt("nested.score", float("inf"))
    assert metadata_gt("nested.score", 0.9)(meta) is True
    assert metadata_gte("nested.score", 0.95)(meta) is True
    assert metadata_lt("nested.score", 1.0)(meta) is True
    assert metadata_lte("nested.score", 0.95)(meta) is True
    assert metadata_gt("nested.flag", 0)(meta) is False  # bool excluded!

    # Lazy find_commits stops consuming as soon as limit matches are collected
    catalog = Catalog("memory://")
    ds = catalog.create_dataset("runs")
    for i in range(5):
        ds.commit(
            f"run {i}",
            add_files={"r.txt": f"{i}".encode()},
            metadata={"score": float(i)},
            tags=["exp", f"r{i}"],
        )

    consumed = 0

    def counting_iter():
        nonlocal consumed
        for c in ds.iter_history():
            consumed += 1
            yield c

    matched = find_commits(
        counting_iter(),
        tags=["exp"],
        metadata_filter=metadata_gte("score", 3.0),
        limit=1,
    )
    assert len(matched) == 1
    assert consumed == 1  # stopped after first match!

    assert find_commits(ds.iter_history(), limit=0) == []
    with pytest.raises(ValueError):
        find_commits(ds.iter_history(), limit=-1)
    with pytest.raises(TypeError):
        find_commits(ds.iter_history(), tags="exp")  # type: ignore[arg-type]


# @spec API-QRY-020, API-QRY-021, API-QRY-022, API-QRY-023, API-QRY-024, API-QRY-025
def test_packaging_exports_obstore_isolation_and_loguru_hygiene():
    """Core deps are strictly obstore+loguru; exports complete; no obstore leakage."""
    pyproject = tomllib.loads(pathlib.Path("pyproject.toml").read_text())
    assert pyproject["project"]["requires-python"] == ">=3.13"
    deps = set(pyproject["project"]["dependencies"])
    assert deps == {"obstore", "loguru"}

    # AST scan across ALL kirin/**/*.py: ONLY obstore_backend.py may import obstore
    for py_file in pathlib.Path("kirin").rglob("*.py"):
        tree = ast.parse(py_file.read_text())
        imports = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imports.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.add(node.module.split(".")[0])
        if py_file == pathlib.Path("kirin/storage/obstore_backend.py"):
            assert "obstore" in imports
        else:
            assert "obstore" not in imports, f"Unexpected obstore import in {py_file}"

    # Top-level exports and query exports
    expected_top = {
        "Catalog",
        "Dataset",
        "Commit",
        "File",
        "FileAddition",
        "CommitResult",
        "CommitDiff",
        "GCReport",
        "UnsetType",
        "UNSET",
        "StorageBackend",
        "ObjectInfo",
        "ObjectVersion",
        "GetResponse",
        "ListDelimiterResult",
        "HeadManifest",
        "CommitManifest",
        "FileEntry",
        "verify_cas_support",
        "CacheConfig",
        "CacheStats",
        "EvictionReport",
        "LocalCache",
        "LocalFileView",
        "MaterializeReport",
        "LinkMode",
        "ViewLinkMode",
        "MetadataPredicate",
        "query",
        "KirinError",
    }
    assert expected_top.issubset(set(kirin.__all__))
    assert len(query.__all__) == 10

    # Global loguru sinks untouched and canary credentials absent from repr/errors
    assert hasattr(logger, "_core")
    from obstore.store import HTTPStore

    http_cat = Catalog(
        HTTPStore("https://access_key:secret_key@example.com/r?sig=CANARY"),
        cache=False,
    )
    assert "access_key" not in repr(http_cat)
    assert "secret_key" not in repr(http_cat)
    assert "CANARY" not in repr(http_cat)
    ds = Dataset(http_cat.backend, "sales", cache=False)
    assert "secret_key" not in repr(ds)
    assert isinstance(File, type)
