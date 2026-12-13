"""Packaging tests: the agent skill and auth extras ship with the distribution."""

import tomllib
import zipfile
from pathlib import Path

import pytest

import kirin
from kirin.skills import SKILL_NAME, skill_path

ROOT = Path(__file__).resolve().parent.parent


def test_skill_path_resolves_to_a_real_file_inside_the_package():
    """skill_path() points at an existing SKILL.md inside kirin/skills/kirin."""
    path = Path(skill_path())
    assert path.name == "SKILL.md"
    assert path.parent.name == SKILL_NAME
    assert path.parent.parent.name == "skills"
    assert path.is_file()
    assert path.is_relative_to(Path(kirin.__file__).parent)
    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\nname: kirin\n")
    assert "## Every dataset has a README" in text


def test_built_wheel_contains_the_skill_as_package_data(tmp_path):
    """The wheel ships kirin/skills/kirin/SKILL.md so `pip install kirin` carries it."""
    import subprocess
    import sys

    try:
        import build  # noqa: F401
    except ImportError:
        pytest.skip("'build' is not installed in this environment")

    dist = tmp_path / "dist"
    subprocess.run(
        [sys.executable, "-m", "build", "--wheel", "--outdir", str(dist), str(ROOT)],
        check=True,
        capture_output=True,
        timeout=300,
    )
    wheel = next(dist.glob("kirin-*.whl"))
    with zipfile.ZipFile(wheel) as zf:
        names = set(zf.namelist())
    assert "kirin/skills/kirin/SKILL.md" in names
    assert "kirin/skills/__init__.py" in names
    # No test, cache, or scratch files leak into the distribution.
    assert not any(n.startswith("tests/") for n in names)
    assert not any("__pycache__" in n for n in names)


def test_pyproject_core_deps_stay_minimal_and_extras_are_declared():
    """Core deps are exactly obstore + loguru; the four auth extras exist."""
    data = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert set(data["project"]["dependencies"]) == {"obstore", "loguru"}
    extras = data["project"]["optional-dependencies"]
    assert {"aws", "gcp", "azure", "all-auth"} <= set(extras)
    assert "boto3" in extras["aws"][0]
    assert extras["gcp"][0].startswith("google-auth")
    assert extras["azure"][0].startswith("azure-identity")
    for name in ("aws", "gcp", "azure"):
        assert set(extras[name]) <= set(extras["all-auth"])
