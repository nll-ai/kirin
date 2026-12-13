"""Owner-private verified LocalCache, eviction, and open_verified_blob.

@spec CACHE-STOR-001, CACHE-STOR-004, CACHE-STOR-005, CACHE-STOR-006,
      CACHE-STOR-007, CACHE-STOR-008, CACHE-STOR-009, CACHE-STOR-010,
      CACHE-STOR-011, CACHE-STOR-012, CACHE-STOR-013, CACHE-STOR-014,
      CACHE-STOR-015, CACHE-STOR-016, CACHE-STOR-020, CACHE-STOR-021,
      CACHE-STOR-022, CACHE-STOR-023, CACHE-STOR-024, CACHE-STOR-025,
      CACHE-STOR-026, CACHE-STOR-027, CACHE-EVCT-001, CACHE-EVCT-002,
      CACHE-EVCT-003, CACHE-EVCT-004, CACHE-EVCT-005, CACHE-EVCT-010,
      CACHE-EVCT-011, CACHE-EVCT-012, CACHE-EVCT-020, CACHE-EVCT-021,
      CACHE-EVCT-022
"""

from __future__ import annotations

import errno
import hashlib
import os
import re
import shutil
import stat
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Collection, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import BinaryIO

from loguru import logger

from kirin.cache.types import (
    EVICT_LOW_WATERMARK_RATIO,
    EVICT_MIN_INTERVAL_SECONDS,
    EVICT_TRIGGER_WRITE_RATIO,
    STALE_TEMP_AGE_SECONDS,
    CacheConfig,
    CacheStats,
    EvictionReport,
)
from kirin.engine.blobs import BlobStore
from kirin.exceptions import (
    CacheEntryTooLargeError,
    CacheError,
    CachePermissionError,
    CorruptManifestError,
    IntegrityError,
    StorageError,
    UnsupportedFormatError,
)
from kirin.storage.layout import validate_dataset_name, validate_sha256
from kirin.storage.manifests import CommitManifest, parse_commit_manifest

if sys.platform != "win32":
    import fcntl
else:
    import msvcrt

CATALOG_ID_RE = re.compile(r"[0-9a-f]{32}")
CLEAR_LOCK_TIMEOUT_SECONDS: float = 30.0
MTIME_REFRESH_INTERVAL_SECONDS: float = 60.0

EVICT_LOCKS_GUARD = threading.Lock()
EVICT_THREAD_LOCKS: dict[Path, threading.Lock] = {}


def reset_evict_locks_after_fork() -> None:
    """Re-initialize per-cache eviction locks in child processes after fork()."""
    global EVICT_LOCKS_GUARD, EVICT_THREAD_LOCKS
    EVICT_LOCKS_GUARD = threading.Lock()
    EVICT_THREAD_LOCKS = {}


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=reset_evict_locks_after_fork)


def get_evict_thread_lock(cache_dir: Path) -> threading.Lock:
    """Return an in-process threading.Lock for cache_dir."""
    with EVICT_LOCKS_GUARD:
        lock = EVICT_THREAD_LOCKS.get(cache_dir)
        if lock is None:
            lock = threading.Lock()
            EVICT_THREAD_LOCKS[cache_dir] = lock
        return lock


def is_link_or_junction(path: Path) -> bool:
    """Return True if path is a symlink or (on Windows) an NTFS junction."""
    if os.path.islink(path):
        return True
    isjunction = getattr(os.path, "isjunction", None)
    if isjunction is not None and isjunction(path):
        return True
    return False


def default_cache_enabled(root_uri: str) -> bool:
    """Return False for file:// and memory:// roots; True for remote stores."""
    lower = root_uri.lower()
    if lower.startswith("file://") or lower.startswith("memory://"):
        return False
    return True


def require_absolute_env_path(raw: str, *, var_name: str) -> Path:
    """Expand ~ on an environment-derived base path and require absoluteness."""
    expanded = Path(raw).expanduser()
    if not expanded.is_absolute():
        raise CacheError(
            f"Environment variable {var_name} must resolve to an absolute path: {raw!r}"
        )
    return expanded


def resolve_default_cache_dir() -> Path:
    """Resolve and validate the OS-standard per-user default cache root."""
    env_override = os.environ.get("KIRIN_CACHE_DIR")
    if env_override is not None and env_override != "":
        return require_absolute_env_path(env_override, var_name="KIRIN_CACHE_DIR")

    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "kirin"
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app is not None and local_app != "":
            return (
                require_absolute_env_path(local_app, var_name="LOCALAPPDATA")
                / "kirin"
                / "cache"
            )
        return Path.home() / "AppData" / "Local" / "kirin" / "cache"

    xdg = os.environ.get("XDG_CACHE_HOME")
    if xdg is not None and xdg != "":
        return require_absolute_env_path(xdg, var_name="XDG_CACHE_HOME") / "kirin"
    return Path.home() / ".cache" / "kirin"


def verify_cache_root(cache_dir: Path) -> Path:
    """Create (if absent) and validate cache root ownership, mode, and symlink safety."""
    raw_path = Path(cache_dir).expanduser()
    if is_link_or_junction(raw_path):
        raise CachePermissionError(
            f"Cache root cannot be a symlink or junction: {raw_path!r}"
        )
    parent = raw_path.parent
    if parent.exists():
        canonical = parent.resolve() / raw_path.name
    else:
        canonical = raw_path
    if is_link_or_junction(canonical):
        raise CachePermissionError(
            f"Cache root cannot be a symlink or junction: {canonical!r}"
        )

    existed = os.path.lexists(canonical)
    if not existed:
        try:
            os.makedirs(canonical, mode=0o700, exist_ok=True)
            if sys.platform != "win32":
                os.chmod(canonical, 0o700)
        except OSError as exc:
            raise CachePermissionError(
                f"Failed to create private cache root {canonical!r}: {exc}"
            ) from exc

    canonical = canonical.parent.resolve() / canonical.name
    if is_link_or_junction(canonical):
        raise CachePermissionError(
            f"Cache root cannot be a symlink or junction: {canonical!r}"
        )

    try:
        st = os.lstat(canonical)
    except OSError as exc:
        raise CachePermissionError(
            f"Cannot stat cache root {canonical!r}: {exc}"
        ) from exc

    if not stat.S_ISDIR(st.st_mode):
        raise CachePermissionError(f"Cache root is not a directory: {canonical!r}")

    if sys.platform != "win32":
        if st.st_uid != os.getuid():
            raise CachePermissionError(
                f"Cache root {canonical!r} is owned by UID {st.st_uid}, "
                f"expected {os.getuid()}"
            )
        if (st.st_mode & 0o077) != 0:
            raise CachePermissionError(
                f"Cache root {canonical!r} has insecure mode "
                f"{oct(stat.S_IMODE(st.st_mode))} (must be 0o700)"
            )

    return canonical


def catalog_id_for_uri(root_uri: str) -> str:
    """Derive 32-hex catalog namespace identifier from sanitized root_uri."""
    return hashlib.sha256(root_uri.encode("utf-8")).hexdigest()[:32]


def check_internal_components(cache_root: Path, target: Path) -> None:
    """Walk components from cache_root to target rejecting any symlink/junction."""
    rel = target.relative_to(cache_root)
    current = cache_root
    for part in rel.parts:
        current = current / part
        if is_link_or_junction(current):
            raise CachePermissionError(
                f"Symlink or junction detected inside cache root: {part!r}"
            )


def ensure_private_dirs(cache_root: Path, target_dir: Path) -> None:
    """Create subdirectories under cache_root with mode 0o700, rejecting symlinks."""
    rel = target_dir.relative_to(cache_root)
    current = cache_root
    for part in rel.parts:
        current = current / part
        if is_link_or_junction(current):
            raise CachePermissionError(
                f"Symlink or junction detected inside cache root: {part!r}"
            )
        if not current.exists():
            os.makedirs(current, mode=0o700, exist_ok=True)
            if sys.platform != "win32":
                try:
                    os.chmod(current, 0o700)
                except OSError:
                    pass
        if is_link_or_junction(current) or not current.is_dir():
            raise CachePermissionError(
                f"Cache directory component is not a real directory: {part!r}"
            )


def open_readonly_nofollow(path: Path) -> BinaryIO:
    """Open path read-only without following symlinks/junctions."""
    if is_link_or_junction(path):
        raise CachePermissionError(
            f"Symlink or junction rejected on cache read: {path.name!r}"
        )
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    if sys.platform == "win32":
        flags |= getattr(os, "O_BINARY", 0)
    raw_fd = os.open(path, flags)
    try:
        return os.fdopen(raw_fd, "rb")
    except BaseException:
        os.close(raw_fd)
        raise


def create_temp_file_nofollow(parent_dir: Path) -> tuple[Path, BinaryIO]:
    """Create a sibling 0o600 .kirin-tmp-<uuid> file without following symlinks."""
    tmp_path = parent_dir / f".kirin-tmp-{uuid.uuid4().hex}"
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    if sys.platform == "win32":
        flags |= getattr(os, "O_BINARY", 0)
    raw_fd = os.open(tmp_path, flags, 0o600)
    try:
        fh = os.fdopen(raw_fd, "wb")
    except BaseException:
        os.close(raw_fd)
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    return tmp_path, fh


def touch_lru_mtime(fh: BinaryIO, path: Path) -> None:
    """Best-effort LRU mtime update on open fd (POSIX) or path (Windows)."""
    try:
        if sys.platform != "win32":
            os.utime(fh.fileno(), None)
        else:
            os.utime(path, None)
    except OSError:
        pass


class LocalCache:
    """Owner-private, verified content-addressed disk cache implementing CommitCache."""

    def __init__(self, config: CacheConfig | None = None) -> None:
        cfg = config if config is not None else CacheConfig()
        raw_dir = (
            cfg.cache_dir if cfg.cache_dir is not None else resolve_default_cache_dir()
        )
        self.root_dir = verify_cache_root(raw_dir)
        self.cache_config = cfg
        self.accounting_lock = threading.Lock()
        self.bytes_written_since_evict: int = 0
        self.writes_since_evict: int = 0
        self.last_evict_monotonic: float = time.monotonic()
        self.active_temps: set[Path] = set()

    @property
    def config(self) -> CacheConfig:
        """Frozen CacheConfig for this LocalCache."""
        return self.cache_config

    @property
    def cache_dir(self) -> Path:
        """Canonical resolved cache root path."""
        return self.root_dir

    def commit_path(self, root_uri: str, dataset_name: str, commit_hash: str) -> Path:
        """Compute cache path for a commit manifest."""
        valid_ds = validate_dataset_name(dataset_name)
        valid_hash = validate_sha256(commit_hash)
        cid = catalog_id_for_uri(root_uri)
        return (
            self.root_dir
            / "catalogs"
            / cid
            / "commits"
            / valid_ds
            / f"{valid_hash}.json"
        )

    def blob_path(self, root_uri: str, expected_hash: str) -> Path:
        """Compute cache path for a blob according to namespace mode."""
        valid_hash = validate_sha256(expected_hash)
        if self.cache_config.namespace == "shared":
            return self.root_dir / "shared-blobs" / valid_hash[:2] / valid_hash[2:]
        cid = catalog_id_for_uri(root_uri)
        return (
            self.root_dir / "catalogs" / cid / "blobs" / valid_hash[:2] / valid_hash[2:]
        )

    def register_active_temp(self, path: Path) -> None:
        """Record an in-flight temp path so local eviction never deletes it."""
        with self.accounting_lock:
            self.active_temps.add(path)

    def unregister_active_temp(self, path: Path) -> None:
        """Remove an in-flight temp path from the active set."""
        with self.accounting_lock:
            self.active_temps.discard(path)

    def maybe_evict(
        self, *, bytes_written: int, protected_paths: Collection[Path] = ()
    ) -> None:
        """Amortized best-effort eviction trigger (5% of budget or 60s interval)."""
        max_bytes = self.cache_config.max_bytes
        if max_bytes is None:
            return
        should_evict = False
        threshold = max(1, int(max_bytes * EVICT_TRIGGER_WRITE_RATIO))
        with self.accounting_lock:
            self.bytes_written_since_evict += bytes_written
            self.writes_since_evict += 1
            elapsed = time.monotonic() - self.last_evict_monotonic
            if self.bytes_written_since_evict >= threshold or (
                elapsed >= EVICT_MIN_INTERVAL_SECONDS and self.writes_since_evict > 0
            ):
                should_evict = True
        if should_evict:
            try:
                self.evict(protected_paths=protected_paths)
            except Exception as exc:
                logger.warning(
                    "Best-effort cache eviction failed: {}", type(exc).__name__
                )

    # --- CommitCache protocol implementation ---

    def get_commit(
        self,
        root_uri: str,
        dataset_name: str,
        commit_hash: str,
    ) -> CommitManifest | None:
        """Read and verify a cached commit manifest from disk (swallowing cache errors)."""
        try:
            valid_ds = validate_dataset_name(dataset_name)
            valid_hash = validate_sha256(commit_hash)
            target = self.commit_path(root_uri, valid_ds, valid_hash)
            check_internal_components(self.root_dir, target)
            if not os.path.lexists(target):
                return None

            with open_readonly_nofollow(target) as fh:
                st = os.fstat(fh.fileno())
                if (
                    not stat.S_ISREG(st.st_mode)
                    or st.st_size > self.cache_config.max_manifest_bytes
                ):
                    logger.warning(
                        "Evicting invalid or oversize cached commit: {!r}",
                        valid_hash[:8],
                    )
                    try:
                        os.unlink(target)
                    except OSError:
                        pass
                    return None
                raw = fh.read()
                try:
                    manifest = parse_commit_manifest(
                        raw, dataset_name=valid_ds, expected_hash=valid_hash
                    )
                except (
                    CorruptManifestError,
                    UnsupportedFormatError,
                    IntegrityError,
                ):
                    logger.warning(
                        "Evicting corrupt cached commit manifest: {!r}",
                        valid_hash[:8],
                    )
                    try:
                        os.unlink(target)
                    except OSError:
                        pass
                    return None
                touch_lru_mtime(fh, target)
                return manifest
        except (CacheError, OSError) as exc:
            logger.warning(
                "Cache get_commit fell back to miss for {!r}: {}",
                commit_hash[:8] if isinstance(commit_hash, str) else commit_hash,
                type(exc).__name__,
            )
            return None

    def put_commit(
        self,
        root_uri: str,
        dataset_name: str,
        raw_bytes: bytes,
        manifest: CommitManifest,
    ) -> None:
        """Best-effort atomic commit manifest cache write."""
        try:
            valid_ds = validate_dataset_name(dataset_name)
            valid_hash = validate_sha256(manifest.hash)
            if len(raw_bytes) > self.cache_config.max_manifest_bytes or (
                self.cache_config.max_bytes is not None
                and len(raw_bytes) > self.cache_config.max_bytes
            ):
                logger.debug(
                    "Skipping commit cache write (size {} exceeds limit)",
                    len(raw_bytes),
                )
                return

            target = self.commit_path(root_uri, valid_ds, valid_hash)
            ensure_private_dirs(self.root_dir, target.parent)
            check_internal_components(self.root_dir, target)

            tmp_path, fh = create_temp_file_nofollow(target.parent)
            self.register_active_temp(tmp_path)
            try:
                with fh:
                    fh.write(raw_bytes)
                    fh.flush()
                os.replace(tmp_path, target)
            finally:
                self.unregister_active_temp(tmp_path)
                try:
                    if os.path.lexists(tmp_path):
                        os.unlink(tmp_path)
                except OSError:
                    pass

            self.maybe_evict(bytes_written=len(raw_bytes), protected_paths=(target,))
        except (CacheError, OSError) as exc:
            logger.warning(
                "Cache put_commit skipped due to local error: {}",
                type(exc).__name__,
            )

    # --- Verified blob caching ---

    def get_blob_path(
        self,
        root_uri: str,
        expected_hash: str,
        expected_size: int,
    ) -> Path | None:
        """Verify and return cached blob path, self-healing on corruption."""
        valid_hash = validate_sha256(expected_hash)
        if type(expected_size) is not int or expected_size < 0:
            raise ValueError("expected_size must be an int >= 0")

        target = self.blob_path(root_uri, valid_hash)
        check_internal_components(self.root_dir, target)
        if not os.path.lexists(target):
            return None

        try:
            with open_readonly_nofollow(target) as fh:
                st = os.fstat(fh.fileno())
                if not stat.S_ISREG(st.st_mode) or st.st_size != expected_size:
                    logger.warning("Evicting corrupt cached blob: {!r}", valid_hash)
                    try:
                        os.unlink(target)
                    except OSError:
                        pass
                    return None
                if self.cache_config.verify_on_hit == "sha256":
                    actual = hashlib.file_digest(fh, "sha256").hexdigest()
                    if actual != valid_hash:
                        logger.warning("Evicting corrupt cached blob: {!r}", valid_hash)
                        try:
                            os.unlink(target)
                        except OSError:
                            pass
                        return None
                touch_lru_mtime(fh, target)
                return target
        except FileNotFoundError:
            return None

    def get_or_fetch_blob(
        self,
        blob_store: BlobStore,
        root_uri: str,
        expected_hash: str,
        expected_size: int,
    ) -> tuple[Path, bool]:
        """Return (cached_path, was_cache_hit), filling atomically on miss."""
        valid_hash = validate_sha256(expected_hash)
        if type(expected_size) is not int or expected_size < 0:
            raise ValueError("expected_size must be an int >= 0")

        existing = self.get_blob_path(root_uri, valid_hash, expected_size)
        if existing is not None:
            return existing, True

        if (
            self.cache_config.max_bytes is not None
            and expected_size > self.cache_config.max_bytes
        ):
            raise CacheEntryTooLargeError(
                f"Blob {valid_hash[:8]!r} ({expected_size} bytes) exceeds "
                f"cache max_bytes ({self.cache_config.max_bytes})"
            )

        target = self.blob_path(root_uri, valid_hash)
        ensure_private_dirs(self.root_dir, target.parent)
        check_internal_components(self.root_dir, target)

        tmp_path, fh = create_temp_file_nofollow(target.parent)
        self.register_active_temp(tmp_path)
        last_touch = time.monotonic()
        try:
            with fh:
                with blob_store.iter_verified_chunks(
                    valid_hash, expected_size
                ) as chunks:
                    for chunk in chunks:
                        fh.write(chunk)
                        now_m = time.monotonic()
                        if now_m - last_touch >= MTIME_REFRESH_INTERVAL_SECONDS:
                            fh.flush()
                            touch_lru_mtime(fh, tmp_path)
                            last_touch = now_m
                fh.flush()
            os.replace(tmp_path, target)
        finally:
            self.unregister_active_temp(tmp_path)
            try:
                if os.path.lexists(tmp_path):
                    os.unlink(tmp_path)
            except OSError:
                pass

        self.maybe_evict(bytes_written=expected_size, protected_paths=(target,))
        return target, False

    def open_verified(
        self,
        blob_store: BlobStore,
        root_uri: str,
        expected_hash: str,
        expected_size: int,
    ) -> AbstractContextManager[BinaryIO]:
        """Return context-managed verified seekable BinaryIO handle."""
        return open_verified_blob(
            blob_store,
            expected_hash,
            expected_size,
            cache=self,
            root_uri=root_uri,
        )

    # --- Eviction, stats, and clear ---

    @contextmanager
    def acquire_evict_lock(
        self, *, blocking: bool, timeout_seconds: float = CLEAR_LOCK_TIMEOUT_SECONDS
    ) -> Iterator[bool]:
        """Acquire per-cache thread lock + .evict.lock OS lock."""
        tlock = get_evict_thread_lock(self.root_dir)
        lock_path = self.root_dir / ".evict.lock"
        if is_link_or_junction(lock_path):
            raise CachePermissionError("Symlink or junction at .evict.lock")

        if blocking:
            acquired_thread = tlock.acquire(timeout=timeout_seconds)
            if not acquired_thread:
                raise CacheError("Timed out waiting for in-process cache eviction lock")
        else:
            acquired_thread = tlock.acquire(blocking=False)
            if not acquired_thread:
                yield False
                return

        try:
            flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(lock_path, flags, 0o600)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise CachePermissionError(".evict.lock is not a regular file")
                if sys.platform != "win32":
                    deadline = time.monotonic() + timeout_seconds
                    while True:
                        try:
                            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            break
                        except BlockingIOError:
                            if not blocking:
                                yield False
                                return
                            if time.monotonic() >= deadline:
                                raise CacheError(
                                    "Timed out waiting for cache .evict.lock"
                                ) from None
                            time.sleep(0.01)
                    try:
                        yield True
                    finally:
                        try:
                            fcntl.flock(fd, fcntl.LOCK_UN)
                        except OSError:
                            pass
                else:
                    if os.fstat(fd).st_size == 0:
                        os.lseek(fd, 0, os.SEEK_SET)
                        os.write(fd, b"\0")
                    deadline = time.monotonic() + timeout_seconds
                    while True:
                        os.lseek(fd, 0, os.SEEK_SET)
                        try:
                            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                            break
                        except OSError as exc:
                            if not blocking:
                                yield False
                                return
                            if time.monotonic() >= deadline:
                                raise CacheError(
                                    "Timed out waiting for cache .evict.lock"
                                ) from None
                            if exc.errno not in (errno.EACCES, errno.EDEADLK):
                                raise CacheError(str(exc)) from exc
                            time.sleep(0.01)
                    try:
                        yield True
                    finally:
                        try:
                            os.lseek(fd, 0, os.SEEK_SET)
                            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                        except OSError:
                            pass
            finally:
                os.close(fd)
        finally:
            tlock.release()

    def scan_cache_entries(
        self,
    ) -> tuple[list[tuple[float, int, Path, str]], list[tuple[float, Path]], int]:
        """Walk catalogs/ and shared-blobs/ without following symlinks/junctions."""
        entries: list[tuple[float, int, Path, str]] = []
        temps: list[tuple[float, Path]] = []
        catalog_count = 0

        catalogs_dir = self.root_dir / "catalogs"
        if catalogs_dir.is_dir() and not is_link_or_junction(catalogs_dir):
            for child in catalogs_dir.iterdir():
                if is_link_or_junction(child) or not child.is_dir():
                    continue
                if CATALOG_ID_RE.fullmatch(child.name):
                    catalog_count += 1
                self.walk_tree_no_links(child, entries, temps)

        shared_dir = self.root_dir / "shared-blobs"
        if shared_dir.is_dir() and not is_link_or_junction(shared_dir):
            self.walk_tree_no_links(shared_dir, entries, temps)

        return entries, temps, catalog_count

    def walk_tree_no_links(
        self,
        root: Path,
        entries: list[tuple[float, int, Path, str]],
        temps: list[tuple[float, Path]],
    ) -> None:
        """Recursively collect regular files under root without following links."""
        stack: list[Path] = [root]
        while stack:
            cur = stack.pop()
            try:
                it = os.scandir(cur)
            except OSError:
                continue
            with it:
                for de in it:
                    p = Path(de.path)
                    if is_link_or_junction(p):
                        continue
                    try:
                        st = de.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(p)
                    elif stat.S_ISREG(st.st_mode):
                        if de.name.startswith(".kirin-tmp-"):
                            temps.append((st.st_mtime, p))
                        else:
                            kind = "commit" if de.name.endswith(".json") else "blob"
                            entries.append((st.st_mtime, st.st_size, p, kind))

    def evict(
        self,
        *,
        protected_paths: Collection[Path] = (),
    ) -> EvictionReport:
        """Sweep stale temps and evict LRU entries down to 90% of max_bytes."""
        with self.acquire_evict_lock(blocking=False) as acquired:
            if not acquired:
                return EvictionReport(
                    evicted_blobs=0,
                    evicted_commits=0,
                    cleaned_temp_files=0,
                    freed_bytes=0,
                    remaining_bytes=0,
                    skipped_busy=True,
                )

            entries, temps, _ = self.scan_cache_entries()
            now_wall = time.time()
            cleaned_temps = 0
            with self.accounting_lock:
                active_snapshot = set(self.active_temps)

            for mtime, tmp_p in temps:
                if tmp_p in active_snapshot:
                    continue
                if now_wall - mtime > STALE_TEMP_AGE_SECONDS:
                    try:
                        os.unlink(tmp_p)
                        cleaned_temps += 1
                    except OSError:
                        pass

            total_bytes = sum(sz for _, sz, _, _ in entries)
            evicted_blobs = 0
            evicted_commits = 0
            freed_bytes = 0

            max_bytes = self.cache_config.max_bytes
            if max_bytes is not None and total_bytes > max_bytes:
                target_bytes = int(max_bytes * EVICT_LOW_WATERMARK_RATIO)
                protected_set = {p.resolve() for p in protected_paths}
                entries.sort(key=lambda item: item[0])
                for _, sz, path, kind in entries:
                    if total_bytes <= target_bytes:
                        break
                    try:
                        if path.resolve() in protected_set:
                            continue
                    except OSError:
                        continue
                    try:
                        os.unlink(path)
                    except (FileNotFoundError, PermissionError):
                        continue
                    total_bytes -= sz
                    freed_bytes += sz
                    if kind == "commit":
                        evicted_commits += 1
                    else:
                        evicted_blobs += 1

            with self.accounting_lock:
                self.bytes_written_since_evict = 0
                self.writes_since_evict = 0
                self.last_evict_monotonic = time.monotonic()

            return EvictionReport(
                evicted_blobs=evicted_blobs,
                evicted_commits=evicted_commits,
                cleaned_temp_files=cleaned_temps,
                freed_bytes=freed_bytes,
                remaining_bytes=total_bytes,
                skipped_busy=False,
            )

    def stats(self) -> CacheStats:
        """Return non-blocking read-only CacheStats."""
        entries, _, catalog_count = self.scan_cache_entries()
        total_bytes = sum(sz for _, sz, _, _ in entries)
        blob_count = sum(1 for _, _, _, k in entries if k == "blob")
        commit_count = sum(1 for _, _, _, k in entries if k == "commit")
        return CacheStats(
            cache_dir=self.root_dir,
            total_bytes=total_bytes,
            blob_count=blob_count,
            commit_count=commit_count,
            catalog_count=catalog_count,
            max_bytes=self.cache_config.max_bytes,
        )

    def clear(self, *, root_uri: str | None = None) -> EvictionReport:
        """Clear either one catalog's namespace or the entire cache under .evict.lock."""
        with self.acquire_evict_lock(blocking=True):
            evicted_blobs = 0
            evicted_commits = 0
            cleaned_temps = 0
            freed_bytes = 0

            if root_uri is None:
                entries, temps, _ = self.scan_cache_entries()
                for _, sz, _, kind in entries:
                    freed_bytes += sz
                    if kind == "commit":
                        evicted_commits += 1
                    else:
                        evicted_blobs += 1
                cleaned_temps = len(temps)
                for sub_name in ("catalogs", "shared-blobs"):
                    sub = self.root_dir / sub_name
                    if sub.exists() and not is_link_or_junction(sub):
                        shutil.rmtree(sub, ignore_errors=True)
                remaining = 0
            else:
                cid = catalog_id_for_uri(root_uri)
                cat_dir = self.root_dir / "catalogs" / cid
                if cat_dir.is_dir() and not is_link_or_junction(cat_dir):
                    entries: list[tuple[float, int, Path, str]] = []
                    temps: list[tuple[float, Path]] = []
                    self.walk_tree_no_links(cat_dir, entries, temps)
                    for _, sz, _, kind in entries:
                        freed_bytes += sz
                        if kind == "commit":
                            evicted_commits += 1
                        else:
                            evicted_blobs += 1
                    cleaned_temps = len(temps)
                    shutil.rmtree(cat_dir, ignore_errors=True)
                rem_entries, _, _ = self.scan_cache_entries()
                remaining = sum(sz for _, sz, _, _ in rem_entries)

            with self.accounting_lock:
                self.bytes_written_since_evict = 0
                self.writes_since_evict = 0
                self.last_evict_monotonic = time.monotonic()

            return EvictionReport(
                evicted_blobs=evicted_blobs,
                evicted_commits=evicted_commits,
                cleaned_temp_files=cleaned_temps,
                freed_bytes=freed_bytes,
                remaining_bytes=remaining,
                skipped_busy=False,
            )


def acquire_verified_blob_handle(
    blob_store: BlobStore,
    expected_hash: str,
    expected_size: int,
    *,
    cache: LocalCache | None,
    root_uri: str | None,
) -> BinaryIO:
    """Acquire a verified seekable BinaryIO handle outside the context-manager yield."""
    if cache is not None:
        if root_uri is None:
            raise ValueError("root_uri is required when cache is provided")
        for attempt in range(2):
            try:
                cached_path, _ = cache.get_or_fetch_blob(
                    blob_store, root_uri, expected_hash, expected_size
                )
                fh = open_readonly_nofollow(cached_path)
                try:
                    st = os.fstat(fh.fileno())
                    if not stat.S_ISREG(st.st_mode) or st.st_size != expected_size:
                        fh.close()
                        raise FileNotFoundError("Cached blob changed size")
                    return fh
                except BaseException:
                    fh.close()
                    raise
            except (IntegrityError, StorageError, CachePermissionError):
                raise
            except FileNotFoundError:
                if attempt == 0:
                    continue
                logger.warning(
                    "Cached blob evicted during open; falling back to temp stream"
                )
                break
            except (CacheEntryTooLargeError, OSError) as exc:
                logger.warning(
                    "Cache open_verified fallback due to {}: streaming to temp file",
                    type(exc).__name__,
                )
                break

    tmp_fh = tempfile.TemporaryFile()
    try:
        with blob_store.iter_verified_chunks(expected_hash, expected_size) as chunks:
            for chunk in chunks:
                tmp_fh.write(chunk)
        tmp_fh.flush()
        tmp_fh.seek(0)
        return tmp_fh  # type: ignore[return-value]
    except BaseException:
        tmp_fh.close()
        raise


@contextmanager
def open_verified_blob(
    blob_store: BlobStore,
    expected_hash: str,
    expected_size: int,
    *,
    cache: LocalCache | None = None,
    root_uri: str | None = None,
) -> Iterator[BinaryIO]:
    """Unified verified seekable read-only BinaryIO context manager."""
    fh = acquire_verified_blob_handle(
        blob_store,
        expected_hash,
        expected_size,
        cache=cache,
        root_uri=root_uri,
    )
    try:
        yield fh
    finally:
        fh.close()
