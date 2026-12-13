"""Bundled agent skills shipped with the kirin package."""

from __future__ import annotations

import importlib.resources

SKILL_NAME: str = "kirin"
"""Name of the bundled skill, matching the directory under ``kirin/skills``."""


def skill_path() -> str:
    """Return the filesystem path of the bundled ``kirin`` ``SKILL.md``.

    Skill loaders and agents that discover kirin at runtime can call this to
    locate the usage guide without guessing the site-packages layout. The
    package is installed as a regular directory, so the path is always real.
    """
    files = importlib.resources.files("kirin") / "skills" / SKILL_NAME
    return str(files / "SKILL.md")


__all__ = ["SKILL_NAME", "skill_path"]
