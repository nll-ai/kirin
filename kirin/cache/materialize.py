"""Safe directory materialization (copy_or_reflink) and LocalFileView.

@spec CACHE-MAT-001, CACHE-MAT-002, CACHE-MAT-003, CACHE-MAT-004,
      CACHE-MAT-005, CACHE-MAT-006, CACHE-MAT-007, CACHE-MAT-008,
      CACHE-MAT-010, CACHE-MAT-011, CACHE-MAT-012, CACHE-MAT-013,
      CACHE-MAT-014, CACHE-MAT-015, CACHE-MAT-016, CACHE-MAT-020,
      CACHE-MAT-021, CACHE-MAT-022, CACHE-MAT-023, CACHE-MAT-024,
      CACHE-MAT-025, CACHE-MAT-026, CACHE-MAT-030, CACHE-MAT-031,
      CACHE-MAT-032
"""

from __future__ import annotations

import ctypes
import errno
import os
import shutil
import sys
import tempfile
import threading
import uuid
import weakref
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from types import MappingProxyType

from loguru import logger

from kirin.cache.store import (
    LocalCache,
    is_link_or_junction,
    open_readonly_nofollow,
)
from kirin.cache.types import LinkMode, MaterializeReport, ViewLinkMode
from kirin.engine.blobs import BlobStore, publish_temp_file
from kirin.exceptions import (
    CacheEntryTooLargeError,
    CacheError,
    CachePermissionError,
    CommitFileNotFoundError,
    IntegrityError,
    InvalidPathError,
    StorageError,
)
from kirin.storage.layout import normalize_logical_path
from kirin.storage.manifests import CommitManifest

if sys.platform == "linux":
    import fcntl

CLONE_NOFOLLOW: int = 0x0001
LINUX_FICLONE: int = 0x40049409
COPY_CHUNK_SIZE: int = 1024 * 1024

REFLINK_UNSUPPORTED_ERRNOS: frozenset[int] = frozenset(
    code
    for name in ("EXDEV", "ENOTSUP", "EOPNOTSUPP", "EINVAL", "EPERM", "ENOSYS")
    if (code := getattr(errno, name, None)) is not None
)
HARDLINK_UNSUPPORTED_ERRNOS: frozenset[int] = frozenset(
    code
    for name in ("EXDEV", "ENOTSUP", "EOPNOTSUPP", "EPERM", "EMLINK")
    if (code := getattr(errno, name, None)) is not None
)

VIEW_REGISTRY_LOCK = threading.Lock()
ACTIVE_VIEWS: dict[int, weakref.ref[LocalFileView]] = {}


def remove_active_view(view_id: int, ref: weakref.ref[LocalFileView]) -> None:
    """Remove finalized LocalFileView from registry safely."""
    with VIEW_REGISTRY_LOCK:
        if ACTIVE_VIEWS.get(view_id) is ref:
            del ACTIVE_VIEWS[view_id]


def invalidate_views_after_fork() -> None:
    """Re-init view registry lock and mark inherited views inactive in child."""
    global VIEW_REGISTRY_LOCK
    VIEW_REGISTRY_LOCK = threading.Lock()
    for ref in list(ACTIVE_VIEWS.values()):
        view = ref()
        if view is not None:
            view.mark_fork_inactive()
    ACTIVE_VIEWS.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=invalidate_views_after_fork)


class MaterializationSymlinkGuard:
    """Enforces symlink/junction containment inside a materialization root."""

    @staticmethod
    def check_dest_root(dest_dir: Path) -> Path:
        """Reject symlink/junction/non-dir dest_dir; create if absent; return root."""
        raw = Path(dest_dir)
        if is_link_or_junction(raw):
            raise InvalidPathError(
                f"Materialization dest_dir cannot be a symlink or junction: {raw!r}"
            )
        if os.path.lexists(raw) and not raw.is_dir():
            raise InvalidPathError(
                f"Materialization dest_dir exists and is not a directory: {raw!r}"
            )
        raw.mkdir(parents=True, exist_ok=True)
        if is_link_or_junction(raw) or not raw.is_dir():
            raise InvalidPathError(
                f"Materialization dest_dir is not a real directory: {raw!r}"
            )
        return raw.resolve()

    @staticmethod
    def check_target(dest_root: Path, normalized_rel_path: str) -> Path:
        """Walk every component from dest_root downward rejecting symlinks/junctions."""
        segments = normalized_rel_path.split("/")
        current = dest_root
        for idx, seg in enumerate(segments):
            current = current / seg
            if is_link_or_junction(current):
                raise InvalidPathError(
                    f"Symlink or junction inside materialization target: {normalized_rel_path!r}"
                )
            if (
                idx < len(segments) - 1
                and os.path.lexists(current)
                and not current.is_dir()
            ):
                raise InvalidPathError(
                    f"Intermediate path component is not a directory: {normalized_rel_path!r}"
                )
        resolved = current.resolve()
        if not resolved.is_relative_to(dest_root):
            raise InvalidPathError(
                f"Materialization target escapes dest_root: {normalized_rel_path!r}"
            )
        return current

    @staticmethod
    def verify_published(dest_root: Path, target: Path) -> None:
        """Post-publish containment check: unlink and raise InvalidPathError on escape."""
        if is_link_or_junction(target) or not target.resolve().is_relative_to(
            dest_root
        ):
            try:
                if os.path.lexists(target):
                    os.unlink(target)
            except OSError:
                pass
            raise InvalidPathError(
                f"Published file escaped dest_root via symlink: {target!r}"
            )


def attempt_reflink_to_temp(src: Path, tmp_path: Path) -> None:
    """Attempt OS-native CoW reflink into fresh tmp_path (raises OSError on failure)."""
    if sys.platform == "darwin":
        libc = ctypes.CDLL(None, use_errno=True)
        clonefile = libc.clonefile
        clonefile.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32]
        clonefile.restype = ctypes.c_int
        rc = clonefile(os.fsencode(src), os.fsencode(tmp_path), CLONE_NOFOLLOW)
        if rc != 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err), str(src), None, str(tmp_path))
        return

    if sys.platform == "linux":
        with open_readonly_nofollow(src) as src_fh:
            flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
            dst_fd = os.open(tmp_path, flags, 0o600)
            try:
                fcntl.ioctl(dst_fd, LINUX_FICLONE, src_fh.fileno())
            finally:
                os.close(dst_fd)
        return

    raise OSError(errno.ENOTSUP, "CoW reflink unsupported on this platform")


def stream_copy_to_temp(src: Path, tmp_path: Path) -> None:
    """Stream-copy src into fresh 0o600 sibling tmp_path without following symlinks."""
    with open_readonly_nofollow(src) as src_fh:
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
        if sys.platform == "win32":
            flags |= getattr(os, "O_BINARY", 0)
        dst_fd = os.open(tmp_path, flags, 0o600)
        try:
            dst_fh = os.fdopen(dst_fd, "wb")
        except BaseException:
            os.close(dst_fd)
            raise
        with dst_fh:
            while True:
                chunk = src_fh.read(COPY_CHUNK_SIZE)
                if not chunk:
                    break
                dst_fh.write(chunk)
            dst_fh.flush()


def copy_or_reflink(
    src: Path,
    dst: Path,
    *,
    mode: LinkMode,
    overwrite: bool,
) -> None:
    """Stage src into sibling .kirin-mat-<uuid> temp file and publish atomically."""
    if mode not in ("auto", "copy", "reflink", "hardlink"):
        raise ValueError(f"Unsupported link_mode: {mode!r}")

    tmp_path = dst.parent / f".kirin-mat-{uuid.uuid4().hex}"
    try:
        if mode in ("auto", "reflink"):
            try:
                attempt_reflink_to_temp(src, tmp_path)
            except FileNotFoundError:
                raise
            except OSError as exc:
                try:
                    if os.path.lexists(tmp_path):
                        os.unlink(tmp_path)
                except OSError:
                    pass
                if exc.errno in REFLINK_UNSUPPORTED_ERRNOS:
                    if mode == "reflink":
                        raise CacheError(
                            f"CoW reflink unsupported for {dst!r}: {exc}"
                        ) from exc
                    stream_copy_to_temp(src, tmp_path)
                else:
                    raise
        elif mode == "copy":
            stream_copy_to_temp(src, tmp_path)
        else:
            # Explicit opt-in hardlink mode
            if sys.platform != "win32":
                os.chmod(src, 0o400)
            try:
                os.link(src, tmp_path)
            except FileNotFoundError:
                raise
            except OSError as exc:
                if exc.errno in HARDLINK_UNSUPPORTED_ERRNOS:
                    raise CacheError(
                        f"Hardlink unsupported between {src!r} and {dst!r}: {exc}"
                    ) from exc
                raise

            # Verify identical inode/device and read-only mode on POSIX
            try:
                st_src = os.lstat(src)
                st_tmp = os.lstat(tmp_path)
                inode_ok = (
                    st_src.st_ino == st_tmp.st_ino and st_src.st_dev == st_tmp.st_dev
                )
                mode_ok = sys.platform == "win32" or (st_tmp.st_mode & 0o222) == 0
            except OSError:
                inode_ok = False
                mode_ok = False

            if not (inode_ok and mode_ok):
                try:
                    if os.path.lexists(tmp_path):
                        os.unlink(tmp_path)
                except OSError:
                    pass
                stream_copy_to_temp(src, tmp_path)

        publish_temp_file(tmp_path, dst, overwrite=overwrite)
    finally:
        try:
            if os.path.lexists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass


def materialize_commit(
    commit: CommitManifest,
    blob_store: BlobStore,
    dest_dir: Path,
    *,
    cache: LocalCache | None = None,
    root_uri: str | None = None,
    paths: Sequence[str] | None = None,
    link_mode: LinkMode = "auto",
    overwrite: bool = False,
) -> MaterializeReport:
    """Materialize a commit (or subset of paths) safely into dest_dir."""
    if link_mode not in ("auto", "copy", "reflink", "hardlink"):
        raise ValueError(f"Invalid link_mode: {link_mode!r}")
    if type(overwrite) is not bool:
        raise ValueError("overwrite must be a bool")
    if cache is not None and root_uri is None:
        raise ValueError("root_uri is required when cache is provided")
    if (
        link_mode == "hardlink"
        and cache is not None
        and cache.config.verify_on_hit != "sha256"
    ):
        raise CacheError(
            "link_mode='hardlink' requires CacheConfig(verify_on_hit='sha256')"
        )

    if paths is None:
        selected_paths = sorted(commit.files.keys())
    else:
        seen: set[str] = set()
        for raw_p in paths:
            norm = normalize_logical_path(raw_p)
            if norm not in commit.files:
                raise CommitFileNotFoundError(commit.dataset_name, norm)
            seen.add(norm)
        selected_paths = sorted(seen)

    dest_root = MaterializationSymlinkGuard.check_dest_root(Path(dest_dir))

    # Pre-flight symlink containment & overwrite=False check across all targets
    targets: dict[str, Path] = {}
    for rel_path in selected_paths:
        target = MaterializationSymlinkGuard.check_target(dest_root, rel_path)
        if not overwrite and os.path.lexists(target):
            raise FileExistsError(f"Destination file already exists: {target!r}")
        targets[rel_path] = target

    cache_hits = 0
    cache_misses = 0
    total_bytes = 0
    materialized: dict[str, Path] = {}

    for rel_path in selected_paths:
        entry = commit.files[rel_path]
        target = targets[rel_path]
        target.parent.mkdir(parents=True, exist_ok=True)
        MaterializationSymlinkGuard.check_target(dest_root, rel_path)

        if cache is not None:
            if root_uri is None:
                raise ValueError("root_uri is required when cache is provided")
            placed = False
            for attempt in range(2):
                try:
                    cached_path, hit = cache.get_or_fetch_blob(
                        blob_store, root_uri, entry.hash, entry.size
                    )
                    copy_or_reflink(
                        cached_path, target, mode=link_mode, overwrite=overwrite
                    )
                    cache_hits += int(hit)
                    cache_misses += int(not hit)
                    placed = True
                    break
                except (
                    IntegrityError,
                    StorageError,
                    CachePermissionError,
                    InvalidPathError,
                    FileExistsError,
                ):
                    raise
                except CacheError as exc:
                    if isinstance(exc, CacheEntryTooLargeError):
                        logger.warning(
                            "Blob {!r} exceeds cache budget; downloading directly",
                            rel_path,
                        )
                        break
                    raise
                except FileNotFoundError:
                    if attempt == 0:
                        continue
                    logger.warning(
                        "Cached blob evicted during staging for {!r}; downloading directly",
                        rel_path,
                    )
                    break
                except OSError as exc:
                    logger.warning(
                        "Cache staging failed for {!r} ({}); downloading directly",
                        rel_path,
                        type(exc).__name__,
                    )
                    break

            if not placed:
                blob_store.download_verified(
                    entry.hash, entry.size, target, overwrite=overwrite
                )
                cache_misses += 1
        else:
            if link_mode != "auto":
                logger.warning(
                    "link_mode={!r} ignored because cache is None; "
                    "performing a verified download instead",
                    link_mode,
                )
            blob_store.download_verified(
                entry.hash, entry.size, target, overwrite=overwrite
            )
            cache_misses += 1

        MaterializationSymlinkGuard.verify_published(dest_root, target)
        materialized[rel_path] = target
        total_bytes += entry.size

    return MaterializeReport(
        dest_dir=dest_root,
        commit_hash=commit.hash,
        files=MappingProxyType(materialized),
        cache_hits=cache_hits,
        cache_misses=cache_misses,
        total_bytes=total_bytes,
    )


class LocalFileView(Mapping[str, Path]):
    """Read-only lazy Mapping[str, Path] context manager backed by LocalCache."""

    def __init__(
        self,
        commit: CommitManifest,
        blob_store: BlobStore,
        *,
        cache: LocalCache | None = None,
        root_uri: str | None = None,
        link_mode: ViewLinkMode = "auto",
    ) -> None:
        if link_mode not in ("auto", "copy", "reflink"):
            raise ValueError(
                f"LocalFileView link_mode must be 'auto', 'copy', or 'reflink'; "
                f"got {link_mode!r}"
            )
        if cache is not None and root_uri is None:
            raise ValueError("root_uri is required when cache is provided")
        self.commit = commit
        self.blob_store = blob_store
        self.cache = cache
        self.root_uri = root_uri
        self.link_mode: ViewLinkMode = link_mode
        self.sorted_keys: tuple[str, ...] = tuple(sorted(commit.files.keys()))
        self.staged: dict[str, Path] = {}
        self.staging_dir: Path | None = None
        self.owner_pid: int | None = None
        self.state: str = "init"  # "init" | "active" | "closed"
        self.view_lock = threading.Lock()

    def mark_fork_inactive(self) -> None:
        """Mark view inactive in a forked child without deleting parent staging dir.

        Called from ``os.register_at_fork(after_in_child=...)`` so a forked child
        can never use (or clean up) the parent's staging directory. The staging
        path is retained so that same-process invalidation still cleans up on
        ``__exit__``; a real child is blocked by the ``owner_pid`` guard.
        """
        self.view_lock = threading.Lock()
        self.state = "closed"
        self.staged.clear()

    def __enter__(self) -> LocalFileView:
        with self.view_lock:
            if self.state != "init":
                raise RuntimeError("LocalFileView cannot be entered more than once")
            staging = Path(tempfile.mkdtemp(prefix="kirin-view-"))
            if sys.platform != "win32":
                os.chmod(staging, 0o700)
            self.staging_dir = staging
            self.owner_pid = os.getpid()
            self.state = "active"
        view_id = id(self)
        ref = weakref.ref(self)
        with VIEW_REGISTRY_LOCK:
            ACTIVE_VIEWS[view_id] = ref
        weakref.finalize(self, remove_active_view, view_id, ref)
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        with VIEW_REGISTRY_LOCK:
            ACTIVE_VIEWS.pop(id(self), None)
        with self.view_lock:
            staging = self.staging_dir
            self.staging_dir = None
            self.state = "closed"
            self.staged.clear()
        # A forked child must never remove the parent's live staging directory.
        if self.owner_pid is not None and os.getpid() != self.owner_pid:
            return
        if staging is not None and staging.exists():
            try:
                shutil.rmtree(staging)
            except OSError as exc:
                logger.warning(
                    "Failed to clean up LocalFileView staging dir: {}",
                    type(exc).__name__,
                )

    def require_active_staging_dir(self) -> Path:
        """Return active staging dir or raise RuntimeError."""
        if self.state != "active" or self.staging_dir is None:
            raise RuntimeError(
                "LocalFileView must be accessed inside an active context manager"
            )
        return self.staging_dir

    def __len__(self) -> int:
        return len(self.sorted_keys)

    def __iter__(self) -> Iterator[str]:
        return iter(self.sorted_keys)

    def __contains__(self, logical_path: object) -> bool:
        if type(logical_path) is not str:
            return False
        try:
            norm = normalize_logical_path(logical_path)
        except (TypeError, InvalidPathError):
            return False
        return norm in self.commit.files

    def __getitem__(self, logical_path: str) -> Path:
        if type(logical_path) is not str:
            raise KeyError(logical_path)
        try:
            norm = normalize_logical_path(logical_path)
        except (TypeError, InvalidPathError):
            raise KeyError(logical_path) from None
        if norm not in self.commit.files:
            raise KeyError(logical_path)

        with self.view_lock:
            staging_dir = self.require_active_staging_dir()
            cached = self.staged.get(norm)
            if cached is not None:
                return cached
            report = materialize_commit(
                self.commit,
                self.blob_store,
                staging_dir,
                cache=self.cache,
                root_uri=self.root_uri,
                paths=[norm],
                link_mode=self.link_mode,
                overwrite=False,
            )
            local_path = report.files[norm]
            self.staged[norm] = local_path
            return local_path

    def materialize_all(self) -> Mapping[str, Path]:
        """Stage all files in the commit and return a sorted immutable mapping."""
        self.require_active_staging_dir()
        for key in self.sorted_keys:
            _ = self[key]
        with self.view_lock:
            return MappingProxyType({k: self.staged[k] for k in self.sorted_keys})

    def materialized_paths(self) -> tuple[str, ...]:
        """Return sorted logical paths already staged without triggering downloads."""
        with self.view_lock:
            return tuple(sorted(self.staged.keys()))
