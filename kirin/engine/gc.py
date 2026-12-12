"""Catalog-scoped fail-closed GarbageCollector with backend clock and pre-delete recheck.

@spec ENG-GC-001, ENG-GC-002, ENG-GC-003, ENG-GC-004, ENG-GC-005, ENG-GC-006,
      ENG-GC-010, ENG-GC-011, ENG-GC-012, ENG-GC-013, ENG-GC-014, ENG-GC-020,
      ENG-GC-021, ENG-GC-022, ENG-GC-023, ENG-GC-024, ENG-GC-025, ENG-GC-030,
      ENG-GC-031, ENG-GC-032, ENG-GC-033
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta
from typing import Literal

from loguru import logger

from kirin.engine.commits import CommitEngine
from kirin.engine.types import GCReport
from kirin.exceptions import (
    ConcurrentCommitError,
    CorruptManifestError,
    IntegrityError,
    InvalidPathError,
    PayloadTooLargeError,
    StorageAuthError,
    StorageNotSupportedError,
    UnsupportedFormatError,
)
from kirin.storage.backend import StorageBackend
from kirin.storage.canonical_json import utc_now
from kirin.storage.layout import (
    blobs_prefix,
    commits_prefix,
    datasets_prefix,
    probe_key,
    validate_dataset_name,
)
from kirin.storage.manifests import COMMIT_MAX_BYTES, parse_commit_manifest
from kirin.storage.types import ObjectInfo, ObjectVersion

BLOB_PATH_RE = re.compile(r"blobs/([0-9a-f]{2})/([0-9a-f]{62})")
CLOCK_SKEW_TOLERANCE = timedelta(minutes=5)


class GarbageCollector:
    """Fail-closed catalog-wide orphan blob and commit collector."""

    def __init__(
        self,
        backend: StorageBackend,
        commit_engine: CommitEngine | None = None,
        *,
        max_manifest_bytes: int = COMMIT_MAX_BYTES,
    ) -> None:
        self.backend = backend
        if commit_engine is None:
            self.commit_engine = CommitEngine(
                backend, max_manifest_bytes=max_manifest_bytes
            )
        else:
            self.commit_engine = commit_engine

    def probe_backend_clock(
        self, *, dry_run: bool
    ) -> tuple[datetime, Literal["backend_probe", "local_clock_fallback"]]:
        """Establish backend UTC reference clock using an ephemeral probe object."""
        pkey = probe_key(uuid.uuid4().hex)
        created = False
        try:
            self.backend.put_if_absent(pkey, b"kirin-gc-clock")
            created = True
            info = self.backend.head(pkey)
            return info.last_modified, "backend_probe"
        except (StorageAuthError, StorageNotSupportedError):
            if dry_run:
                logger.warning(
                    "GC clock probe unavailable in read-only dry_run; "
                    "falling back to local UTC clock"
                )
                return utc_now(), "local_clock_fallback"
            raise
        finally:
            if created:
                try:
                    self.backend.delete(pkey, missing_ok=True)
                except Exception:
                    pass

    def collect(
        self,
        *,
        older_than: timedelta = timedelta(hours=24),
        dry_run: bool = True,
        delete_orphan_commits: bool = True,
    ) -> GCReport:
        """Run fail-closed catalog mark-and-sweep garbage collection."""
        # --- Step 1: Validate inputs ---
        if not isinstance(older_than, timedelta):
            raise TypeError(
                f"older_than must be a timedelta, got {type(older_than).__name__}"
            )
        if older_than < timedelta(0):
            raise ValueError("older_than must be >= timedelta(0)")
        if type(dry_run) is not bool:
            raise TypeError(f"dry_run must be a bool, got {type(dry_run).__name__}")
        if type(delete_orphan_commits) is not bool:
            raise TypeError(
                f"delete_orphan_commits must be a bool, "
                f"got {type(delete_orphan_commits).__name__}"
            )
        if older_than == timedelta(0):
            logger.warning(
                "GC called with older_than=0: grace-window protection is disabled"
            )

        # --- Step 2: List ALL blobs FIRST (before scanning datasets) ---
        all_blobs: dict[str, ObjectInfo] = {}
        for info in self.backend.list_prefix(blobs_prefix()):
            match = BLOB_PATH_RE.fullmatch(info.path)
            if match is None:
                logger.warning("Ignoring unrecognized blob key: {!r}", info.path)
                continue
            blob_hash = match.group(1) + match.group(2)
            all_blobs[blob_hash] = info

        # --- Step 3: Establish backend-derived reference_time and cutoff_time ---
        reference_time, clock_source = self.probe_backend_clock(dry_run=dry_run)
        cutoff_time = reference_time - older_than

        for info in all_blobs.values():
            if info.last_modified > reference_time + CLOCK_SKEW_TOLERANCE:
                logger.warning(
                    "Clock skew detected: blob {!r} has future last_modified {!r}",
                    info.path,
                    info.last_modified.isoformat(),
                )

        # --- Step 4: Mark reachable commits, grace manifests, and orphan commits ---
        datasets_listing = self.backend.list_with_delimiter(datasets_prefix())
        prefix_head = datasets_prefix() + "/"
        observed_heads: dict[str, ObjectVersion | None] = {}
        live_blobs: set[str] = set()
        live_commits: dict[str, set[str]] = {}
        orphan_commit_candidates: list[ObjectInfo] = []
        scanned_datasets = 0
        scanned_commits = 0
        max_bytes = self.commit_engine.max_manifest_bytes

        for raw_prefix in datasets_listing.common_prefixes:
            if not raw_prefix.startswith(prefix_head):
                continue
            name_seg = raw_prefix[len(prefix_head) :]
            try:
                ds_name = validate_dataset_name(name_seg)
            except (TypeError, InvalidPathError):
                logger.warning("Skipping invalid dataset dir: {!r}", raw_prefix)
                continue

            scanned_datasets += 1
            live_commits[ds_name] = set()
            head_state = self.commit_engine.read_head(ds_name)
            observed_heads[ds_name] = head_state[1] if head_state is not None else None

            if head_state is not None and head_state[0].head is not None:
                for commit in self.commit_engine.iter_history(ds_name):
                    scanned_commits += 1
                    live_commits[ds_name].add(commit.hash)
                    for entry in commit.files.values():
                        live_blobs.add(entry.hash)

            commit_re = re.compile(
                rf"datasets/{re.escape(ds_name)}/commits/([0-9a-f]{{64}})\.json"
            )
            for c_info in self.backend.list_prefix(commits_prefix(ds_name)):
                if c_info.last_modified > reference_time + CLOCK_SKEW_TOLERANCE:
                    logger.warning(
                        "Clock skew detected: commit {!r} has future last_modified {!r}",
                        c_info.path,
                        c_info.last_modified.isoformat(),
                    )
                c_match = commit_re.fullmatch(c_info.path)
                if c_match is None:
                    logger.warning(
                        "Ignoring unrecognized commit key: {!r}", c_info.path
                    )
                    continue
                c_hash = c_match.group(1)
                if c_hash in live_commits[ds_name]:
                    continue

                scanned_commits += 1
                if c_info.last_modified > cutoff_time:
                    # Within grace window: read, verify, mark live (abort on any error)
                    try:
                        c_resp = self.backend.get_bytes(
                            c_info.path, max_bytes=max_bytes
                        )
                    except PayloadTooLargeError as exc:
                        raise CorruptManifestError(
                            f"Grace-window commit {c_info.path!r} exceeds max_manifest_bytes"
                        ) from exc
                    manifest = parse_commit_manifest(
                        c_resp.data, dataset_name=ds_name, expected_hash=c_hash
                    )
                    for entry in manifest.files.values():
                        live_blobs.add(entry.hash)
                else:
                    # Past cutoff and unreachable: parse before deciding deletion
                    try:
                        c_resp = self.backend.get_bytes(
                            c_info.path, max_bytes=max_bytes
                        )
                        manifest = parse_commit_manifest(
                            c_resp.data, dataset_name=ds_name, expected_hash=c_hash
                        )
                    except UnsupportedFormatError:
                        raise
                    except (CorruptManifestError, IntegrityError, PayloadTooLargeError):
                        if delete_orphan_commits:
                            orphan_commit_candidates.append(c_info)
                        else:
                            logger.warning(
                                "Preserving corrupt unreachable commit past cutoff: {!r}",
                                c_info.path,
                            )
                    else:
                        if not delete_orphan_commits:
                            for entry in manifest.files.values():
                                live_blobs.add(entry.hash)
                        else:
                            orphan_commit_candidates.append(c_info)

        # --- Step 5: Compute deletion sets ---
        orphan_blob_infos: list[ObjectInfo] = []
        orphan_blob_hashes: list[str] = []
        skipped_grace_hashes: list[str] = []

        for blob_hash, b_info in all_blobs.items():
            if blob_hash in live_blobs:
                continue
            if b_info.last_modified <= cutoff_time:
                orphan_blob_infos.append(b_info)
                orphan_blob_hashes.append(blob_hash)
            else:
                skipped_grace_hashes.append(blob_hash)

        commits_to_delete = orphan_commit_candidates if delete_orphan_commits else []

        # --- Step 6: Pre-delete quiescence recheck & delete ---
        if not dry_run and (commits_to_delete or orphan_blob_infos):
            recheck_listing = self.backend.list_with_delimiter(datasets_prefix())
            recheck_heads: dict[str, ObjectVersion | None] = {}
            for raw_prefix in recheck_listing.common_prefixes:
                if not raw_prefix.startswith(prefix_head):
                    continue
                name_seg = raw_prefix[len(prefix_head) :]
                try:
                    ds_name = validate_dataset_name(name_seg)
                except (TypeError, InvalidPathError):
                    continue
                head_state = self.commit_engine.read_head(ds_name)
                recheck_heads[ds_name] = (
                    head_state[1] if head_state is not None else None
                )

            if recheck_heads != observed_heads:
                raise ConcurrentCommitError(
                    "<catalog>",
                    expected_parent=None,
                    message=(
                        "Catalog dataset heads changed during GC marking; "
                        "aborting before deletion"
                    ),
                )

            if commits_to_delete:
                self.backend.delete_many(
                    [c.path for c in commits_to_delete], missing_ok=True
                )
            if orphan_blob_infos:
                self.backend.delete_many(
                    [b.path for b in orphan_blob_infos], missing_ok=True
                )

        reclaimable = sum(b.size for b in orphan_blob_infos) + sum(
            c.size for c in commits_to_delete
        )

        return GCReport(
            dry_run=dry_run,
            reference_time=reference_time,
            clock_source=clock_source,
            cutoff_time=cutoff_time,
            scanned_datasets=scanned_datasets,
            scanned_commits=scanned_commits,
            scanned_blobs=len(all_blobs),
            live_blobs=len(live_blobs),
            orphan_blobs=tuple(sorted(orphan_blob_hashes)),
            skipped_grace_blobs=tuple(sorted(skipped_grace_hashes)),
            orphan_commits=tuple(sorted(c.path for c in commits_to_delete)),
            reclaimable_bytes=reclaimable,
        )
