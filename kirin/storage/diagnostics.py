"""Backend CAS and atomic abort capability self-test diagnostic.

@spec STOR-CAS-040, STOR-CAS-041, STOR-CAS-042, STOR-CAS-043, STOR-CAS-044
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

from kirin.exceptions import (
    ObjectAlreadyExistsError,
    PreconditionFailedError,
    StorageNotSupportedError,
)
from kirin.storage.backend import StorageBackend
from kirin.storage.layout import probe_key


class ProbeAbortSentinel(Exception):
    """Sentinel exception raised intentionally mid-stream during CAS probing."""


def failing_probe_stream() -> Iterator[bytes]:
    """Yield one chunk then raise ProbeAbortSentinel to test upload abort."""
    yield b"kirin-abort-probe"
    raise ProbeAbortSentinel("intentional mid-stream probe abort")


def verify_cas_support(backend: StorageBackend) -> None:
    """Verify backend enforces conditional writes and atomic abort semantics."""
    key_cas = probe_key(uuid.uuid4().hex)
    key_abort = probe_key(uuid.uuid4().hex)
    created_keys: list[str] = []

    try:
        # Check 1: put_if_absent creates key and rejects duplicate create
        created_keys.append(key_cas)
        ver1 = backend.put_if_absent(key_cas, b"kirin-cas-probe-v1")
        try:
            backend.put_if_absent(key_cas, b"kirin-cas-probe-dup")
        except ObjectAlreadyExistsError:
            pass
        else:
            raise StorageNotSupportedError(
                f"Backend {backend.root_uri!r} silently ignored put_if_absent duplicate"
            )

        # Check 2: put_if_match succeeds with current version and rejects stale version
        backend.put_if_match(key_cas, b"kirin-cas-probe-v2", ver1)
        try:
            backend.put_if_match(key_cas, b"kirin-cas-probe-stale", ver1)
        except PreconditionFailedError:
            pass
        else:
            raise StorageNotSupportedError(
                f"Backend {backend.root_uri!r} silently ignored stale put_if_match"
            )

        # Check 3: mid-stream iterator exception aborts without publishing key
        created_keys.append(key_abort)
        try:
            backend.put_if_absent(key_abort, failing_probe_stream())
        except ProbeAbortSentinel:
            pass
        else:
            raise StorageNotSupportedError(
                f"Backend {backend.root_uri!r} did not propagate iterator error on put_if_absent"
            )
        if backend.exists(key_abort):
            raise StorageNotSupportedError(
                f"Backend {backend.root_uri!r} published key after mid-stream iterator abort"
            )
    except StorageNotSupportedError:
        raise
    except Exception as exc:
        raise StorageNotSupportedError(
            f"Backend {backend.root_uri!r} failed CAS verification: {type(exc).__name__}"
        ) from None
    finally:
        for pkey in created_keys:
            try:
                backend.delete(pkey, missing_ok=True)
            except Exception:
                pass
