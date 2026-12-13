"""Pure-stdlib external credential helper (shell=False, bounded stdout, stderr=DEVNULL).

@spec AUTH-CRED-004, AUTH-CRED-005, AUTH-CRED-020, AUTH-CRED-021,
      AUTH-CRED-022, AUTH-CRED-023, AUTH-CRED-024, AUTH-SEC-010,
      AUTH-SEC-011, AUTH-SEC-014
"""

from __future__ import annotations

import os
import selectors
import shutil
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from loguru import logger

from kirin.auth.types import (
    CREDENTIAL_REFRESH_MARGIN_SECONDS,
    SingleFlightCredentialCache,
    VendorProviderKind,
    normalize_credential_payload,
    validate_positive_timeout,
    validate_provider_kind,
)
from kirin.exceptions import (
    CorruptManifestError,
    PayloadTooLargeError,
    StorageAuthError,
    StorageConfigError,
)
from kirin.storage.canonical_json import parse_strict_json

COMMAND_OUTPUT_MAX_BYTES: int = 65_536  # 64 KiB
DEFAULT_COMMAND_TIMEOUT_SECONDS: float = 30.0


def resolve_executable_path(raw_exe: str) -> str:
    """Resolve executable to an absolute path (excluding CWD on Windows)."""
    p = Path(raw_exe)
    if p.is_absolute():
        if not p.exists() or not stat.S_ISREG(os.stat(p).st_mode):
            raise StorageConfigError(
                f"Credential command executable not found or not a file: {raw_exe!r}"
            )
        if sys.platform != "win32" and not os.access(p, os.X_OK):
            raise StorageConfigError(
                f"Credential command is not executable: {raw_exe!r}"
            )
        return str(p)

    search_path = os.environ.get("PATH", "")
    if sys.platform == "win32":
        # Strip empty/'.' entries to prevent CWD-first hijacking
        parts = [seg for seg in search_path.split(os.pathsep) if seg and seg != "."]
        search_path = os.pathsep.join(parts)
    resolved = shutil.which(raw_exe, path=search_path)
    if resolved is None:
        raise StorageConfigError(
            f"Credential command executable not found on PATH: {raw_exe!r}"
        )
    resolved_abs = str(Path(resolved).resolve())
    logger.debug("Resolved credential helper executable to {!r}", resolved_abs)
    return resolved_abs


def read_pipe_bounded_posix(
    proc: subprocess.Popen[bytes], *, max_bytes: int, timeout_seconds: float
) -> bytes:
    """Read stdout incrementally up to max_bytes + 1 with hard deadline on POSIX."""
    assert proc.stdout is not None
    buf = bytearray()
    deadline = time.monotonic() + timeout_seconds
    sel = selectors.DefaultSelector()
    sel.register(proc.stdout, selectors.EVENT_READ)
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                proc.kill()
                proc.wait()
                raise StorageAuthError("Credential command timed out")
            events = sel.select(timeout=remaining)
            if not events:
                proc.kill()
                proc.wait()
                raise StorageAuthError("Credential command timed out")
            chunk = os.read(proc.stdout.fileno(), 4096)
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > max_bytes:
                proc.kill()
                proc.wait()
                raise PayloadTooLargeError(
                    f"Credential command stdout exceeded {max_bytes} bytes"
                )
    finally:
        sel.close()
        proc.stdout.close()

    remaining = max(0.0, deadline - time.monotonic())
    try:
        proc.wait(timeout=remaining)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        raise StorageAuthError("Credential command timed out") from None
    return bytes(buf)


def read_pipe_bounded_windows(
    proc: subprocess.Popen[bytes], *, max_bytes: int, timeout_seconds: float
) -> bytes:
    """Read stdout incrementally up to max_bytes + 1 with hard deadline on Windows."""
    assert proc.stdout is not None
    buf = bytearray()
    overflow = {"flag": False}

    def reader() -> None:
        assert proc.stdout is not None
        try:
            while True:
                chunk = proc.stdout.read(4096)
                if not chunk:
                    break
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    overflow["flag"] = True
                    proc.kill()
                    return
        except (OSError, ValueError):
            return

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    t.join(timeout=timeout_seconds)
    if t.is_alive():
        proc.kill()
        proc.wait()
        proc.stdout.close()
        raise StorageAuthError("Credential command timed out")
    proc.stdout.close()
    if overflow["flag"]:
        proc.wait()
        raise PayloadTooLargeError(
            f"Credential command stdout exceeded {max_bytes} bytes"
        )
    try:
        proc.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        raise StorageAuthError("Credential command timed out") from None
    return bytes(buf)


class CommandCredentialProvider:
    """External shell=False credential command helper with bounded stdout."""

    def __init__(
        self,
        command: Sequence[str],
        *,
        provider: VendorProviderKind,
        timeout_seconds: float = DEFAULT_COMMAND_TIMEOUT_SECONDS,
        env: Mapping[str, str] | None = None,
        inherit_env: bool = True,
        cache_ttl_seconds: float | None = None,
        refresh_margin_seconds: float = CREDENTIAL_REFRESH_MARGIN_SECONDS,
    ) -> None:
        if isinstance(command, (str, bytes)) or not isinstance(command, Sequence):
            raise TypeError(
                "command must be a non-empty Sequence[str], not a bare str or bytes"
            )
        if not command:
            raise ValueError("command cannot be empty")
        validated_argv: list[str] = []
        for idx, arg in enumerate(command):
            if type(arg) is not str or arg == "" or "\x00" in arg:
                raise ValueError(
                    f"command[{idx}] must be a non-empty str without NUL bytes"
                )
            validated_argv.append(arg)

        self.provider: VendorProviderKind = validate_provider_kind(provider)
        self.timeout_seconds = validate_positive_timeout(timeout_seconds)
        if type(inherit_env) is not bool:
            raise ValueError("inherit_env must be a bool")

        self.resolved_exe = resolve_executable_path(validated_argv[0])
        self.argv = (self.resolved_exe, *validated_argv[1:])
        self.inherit_env = inherit_env
        if env is not None:
            if not isinstance(env, Mapping):
                raise TypeError("env must be a Mapping[str, str] or None")
            for k, v in env.items():
                if type(k) is not str or type(v) is not str:
                    raise ValueError("env keys and values must be str")
            self.extra_env: dict[str, str] | None = dict(env)
        else:
            self.extra_env = None

        self.cache = SingleFlightCredentialCache(
            refresh_margin_seconds=refresh_margin_seconds,
            cache_ttl_seconds=cache_ttl_seconds,
        )

    def invalidate(self) -> None:
        """Clear cached credential so the next invocation runs the helper again."""
        self.cache.invalidate()

    def build_child_env(self) -> dict[str, str]:
        """Construct child environment honoring inherit_env."""
        if self.inherit_env:
            merged = dict(os.environ)
            if self.extra_env:
                merged.update(self.extra_env)
            return merged
        return dict(self.extra_env or {})

    def fetch_once(self) -> dict[str, Any]:
        """Execute helper command with bounded pipe reading and zero stderr leaks."""
        child_env = self.build_child_env()
        try:
            proc = subprocess.Popen(
                list(self.argv),
                shell=False,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=child_env,
            )
        except OSError as exc:
            raise StorageAuthError(
                f"Failed to spawn credential command {Path(self.resolved_exe).name!r}: "
                f"{type(exc).__name__}"
            ) from None

        if sys.platform != "win32":
            raw_stdout = read_pipe_bounded_posix(
                proc,
                max_bytes=COMMAND_OUTPUT_MAX_BYTES,
                timeout_seconds=self.timeout_seconds,
            )
        else:
            raw_stdout = read_pipe_bounded_windows(
                proc,
                max_bytes=COMMAND_OUTPUT_MAX_BYTES,
                timeout_seconds=self.timeout_seconds,
            )

        if proc.returncode != 0:
            raise StorageAuthError(
                f"Credential command exited with status {proc.returncode}"
            )

        try:
            parsed = parse_strict_json(raw_stdout)
        except CorruptManifestError as exc:
            raise StorageAuthError(
                f"Credential command returned malformed JSON: {type(exc).__name__}"
            ) from None

        if self.provider == "s3" and "Version" in parsed:
            ver = parsed["Version"]
            if type(ver) is not int or ver != 1:
                raise StorageAuthError(
                    f"Unsupported credential_process Version: {ver!r} (expected 1)"
                )

        return normalize_credential_payload(parsed, provider=self.provider)

    def __call__(self) -> dict[str, Any]:
        """Return cached or freshly executed credential dict."""
        return self.cache.get_or_fetch(self.fetch_once)

    def __repr__(self) -> str:
        return (
            f"CommandCredentialProvider(executable={self.resolved_exe!r}, "
            f"provider={self.provider!r})"
        )
