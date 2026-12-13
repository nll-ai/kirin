"""CommitEngine: dataset lifecycle, 3-step CAS commits, history, and pure diffing.

@spec ENG-CMT-001, ENG-CMT-002, ENG-CMT-003, ENG-CMT-004, ENG-CMT-005,
      ENG-CMT-006, ENG-CMT-007, ENG-CMT-008, ENG-CMT-009, ENG-CMT-010,
      ENG-CMT-011, ENG-CMT-012, ENG-CMT-013, ENG-CMT-014, ENG-CMT-015,
      ENG-CMT-016, ENG-CMT-020, ENG-CMT-021, ENG-CMT-022, ENG-CMT-023,
      ENG-CMT-024, ENG-CMT-025, ENG-CMT-026, ENG-CMT-027, ENG-CMT-028,
      ENG-CMT-029, ENG-CMT-030, ENG-CMT-040, ENG-CMT-041, ENG-CMT-042,
      ENG-CMT-043, ENG-CMT-044, ENG-CMT-045, ENG-CMT-050, ENG-CMT-051
"""

from __future__ import annotations

import mimetypes
import re
from collections.abc import Iterator, Mapping, Sequence
from types import MappingProxyType
from typing import Any, Protocol

from loguru import logger

from kirin.engine.blobs import BlobStore
from kirin.engine.types import (
    UNSET,
    CommitDiff,
    CommitResult,
    FileAddition,
    UnsetType,
)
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
    ObjectAlreadyExistsError,
    ObjectNotFoundError,
    PayloadTooLargeError,
    PreconditionFailedError,
)
from kirin.storage.backend import StorageBackend
from kirin.storage.canonical_json import (
    compute_commit_hash,
    dumps_jcs,
    freeze_json_value,
    utc_now,
)
from kirin.storage.layout import (
    commit_key,
    commits_prefix,
    datasets_prefix,
    head_key,
    normalize_logical_path,
    validate_dataset_name,
    validate_sha256,
)
from kirin.storage.manifests import (
    COMMIT_MAX_BYTES,
    FORMAT_VERSION,
    HEAD_MAX_BYTES,
    CommitManifest,
    FileEntry,
    HeadManifest,
    commit_manifest_to_payload,
    file_entry_to_payload,
    parse_commit_manifest,
    parse_head_manifest,
    serialize_commit_manifest,
    serialize_head_manifest,
    validate_content_type,
    validate_description,
    validate_message,
    validate_tag,
)
from kirin.storage.types import ObjectVersion

COMMIT_REF_RE = re.compile(r"[0-9a-f]{4,64}")


class CommitCache(Protocol):
    """Optional trusted read-through cache hook for verified CommitManifests."""

    def get_commit(
        self,
        root_uri: str,
        dataset_name: str,
        commit_hash: str,
    ) -> CommitManifest | None:
        """Return a verified deeply frozen CommitManifest, or None on miss."""
        ...

    def put_commit(
        self,
        root_uri: str,
        dataset_name: str,
        raw_bytes: bytes,
        manifest: CommitManifest,
    ) -> None:
        """Best-effort cache population after a verified read or write."""
        ...


def check_sequential_path_addition(candidate_keys: set[str], norm_path: str) -> None:
    """Verify adding norm_path causes no case-folded or segment-prefix collision."""
    if norm_path in candidate_keys:
        return
    folded = norm_path.casefold()
    new_segs = tuple(folded.split("/"))
    for existing in candidate_keys:
        ex_folded = existing.casefold()
        if ex_folded == folded:
            raise InvalidPathError(
                f"Case-folded path collision between {existing!r} and {norm_path!r}"
            )
        ex_segs = tuple(ex_folded.split("/"))
        if len(ex_segs) < len(new_segs) and new_segs[: len(ex_segs)] == ex_segs:
            raise InvalidPathError(
                f"Path prefix collision between {existing!r} and {norm_path!r}"
            )
        if len(new_segs) < len(ex_segs) and ex_segs[: len(new_segs)] == new_segs:
            raise InvalidPathError(
                f"Path prefix collision between {norm_path!r} and {existing!r}"
            )
    candidate_keys.add(norm_path)


def validate_metadata_mapping(
    metadata: Any, *, max_depth: int, label: str
) -> dict[str, Any]:
    """Validate metadata is a Mapping with str keys conforming to JCS & depth."""
    if not isinstance(metadata, Mapping):
        raise ValueError(f"{label} must be a Mapping, got {type(metadata).__name__}")
    for key in metadata:
        if type(key) is not str:
            raise ValueError(f"{label} keys must be str, got {type(key).__name__}")
    # Enforce exact JCS domain and embedding depth upfront
    dumps_jcs(metadata, max_depth=max_depth)
    return dict(metadata)


def diff_commits(older: CommitManifest, newer: CommitManifest) -> CommitDiff:
    """Pure, zero-I/O diff between two CommitManifest snapshots using JCS equality."""
    older_keys = set(older.files.keys())
    newer_keys = set(newer.files.keys())

    added_files = MappingProxyType(
        {k: newer.files[k] for k in sorted(newer_keys - older_keys)}
    )
    removed_files = MappingProxyType(
        {k: older.files[k] for k in sorted(older_keys - newer_keys)}
    )

    modified: dict[str, tuple[FileEntry, FileEntry]] = {}
    unchanged: list[str] = []
    for k in sorted(older_keys & newer_keys):
        old_e = older.files[k]
        new_e = newer.files[k]
        if dumps_jcs(file_entry_to_payload(old_e)) != dumps_jcs(
            file_entry_to_payload(new_e)
        ):
            modified[k] = (old_e, new_e)
        else:
            unchanged.append(k)

    older_tag_set = set(older.tags)
    newer_tag_set = set(newer.tags)
    added_tags = tuple(t for t in newer.tags if t not in older_tag_set)
    removed_tags = tuple(t for t in older.tags if t not in newer_tag_set)

    old_meta_keys = set(older.metadata.keys())
    new_meta_keys = set(newer.metadata.keys())
    meta_added = MappingProxyType(
        {k: newer.metadata[k] for k in sorted(new_meta_keys - old_meta_keys)}
    )
    meta_removed = MappingProxyType(
        {k: older.metadata[k] for k in sorted(old_meta_keys - new_meta_keys)}
    )
    meta_changed = MappingProxyType(
        {
            k: (older.metadata[k], newer.metadata[k])
            for k in sorted(old_meta_keys & new_meta_keys)
            if dumps_jcs(older.metadata[k]) != dumps_jcs(newer.metadata[k])
        }
    )

    return CommitDiff(
        older_hash=older.hash,
        newer_hash=newer.hash,
        added_files=added_files,
        removed_files=removed_files,
        modified_files=MappingProxyType(modified),
        unchanged_files=tuple(unchanged),
        added_tags=added_tags,
        removed_tags=removed_tags,
        metadata_added=meta_added,
        metadata_removed=meta_removed,
        metadata_changed=meta_changed,
    )


README_PATH: str = "README.md"


def render_seed_readme(dataset_name: str, description: str) -> bytes:
    """Render the initial README.md seeded into every new dataset.

    The README is an ordinary versioned file: callers and agents rewrite it
    wholesale whenever their understanding of the dataset changes. This seed
    only guarantees no dataset is born without context. Output is deterministic
    in (name, description) so the seed blob deduplicates across catalogs.
    """
    title = f"# {dataset_name}"
    lines = [title, ""]
    if description.strip():
        lines += [description.strip(), ""]
    lines += [
        "## Why this dataset exists",
        "",
        "_Replace this section with the purpose, scope, and intended audience of "
        "the dataset._",
        "",
        "## How to use it",
        "",
        "_Describe the files, their schemas, and how they are produced._",
        "",
    ]
    return "\n".join(lines).encode("utf-8")


class CommitEngine:
    """Stateless linear commit engine over a thread-safe StorageBackend."""

    def __init__(
        self,
        backend: StorageBackend,
        blob_store: BlobStore | None = None,
        commit_cache: CommitCache | None = None,
        *,
        max_manifest_bytes: int = COMMIT_MAX_BYTES,
    ) -> None:
        if type(max_manifest_bytes) is not int or max_manifest_bytes < 1:
            raise ValueError("max_manifest_bytes must be an int >= 1")
        self.storage_backend = backend
        self.blobs = blob_store if blob_store is not None else BlobStore(backend)
        self.commit_cache = commit_cache
        self.manifest_byte_limit = max_manifest_bytes

    @property
    def backend(self) -> StorageBackend:
        """Underlying StorageBackend."""
        return self.storage_backend

    @property
    def blob_store(self) -> BlobStore:
        """Shared BlobStore used by this CommitEngine."""
        return self.blobs

    @property
    def max_manifest_bytes(self) -> int:
        """Maximum commit manifest size in bytes."""
        return self.manifest_byte_limit

    def dataset_exists(self, dataset_name: str) -> bool:
        """Return True iff datasets/<name>/head.json exists."""
        valid = validate_dataset_name(dataset_name)
        return self.storage_backend.exists(head_key(valid))

    def list_datasets(self) -> list[str]:
        """Return sorted valid dataset names that have an existing head.json."""
        result = self.storage_backend.list_with_delimiter(datasets_prefix())
        names: list[str] = []
        prefix_head = datasets_prefix() + "/"
        for raw_prefix in result.common_prefixes:
            if not raw_prefix.startswith(prefix_head):
                continue
            segment = raw_prefix[len(prefix_head) :]
            try:
                valid_name = validate_dataset_name(segment)
            except (TypeError, InvalidPathError):
                logger.warning("Skipping invalid dataset prefix: {!r}", segment)
                continue
            if self.storage_backend.exists(head_key(valid_name)):
                names.append(valid_name)
        return sorted(names)

    def read_head_with_raw(
        self, dataset_name: str
    ) -> tuple[HeadManifest, ObjectVersion, bytes] | None:
        """Read head.json via get_bytes(), returning (HeadManifest, ObjectVersion, raw)."""
        valid = validate_dataset_name(dataset_name)
        try:
            resp = self.storage_backend.get_bytes(
                head_key(valid), max_bytes=HEAD_MAX_BYTES
            )
        except ObjectNotFoundError:
            return None
        except PayloadTooLargeError as exc:
            raise CorruptManifestError(
                f"head.json for dataset {valid!r} exceeds HEAD_MAX_BYTES"
            ) from exc
        manifest = parse_head_manifest(resp.data, dataset_name=valid)
        return manifest, resp.info.version, resp.data

    def read_head(self, dataset_name: str) -> tuple[HeadManifest, ObjectVersion] | None:
        """Read head.json via get_bytes(), returning (HeadManifest, ObjectVersion) or None."""
        state = self.read_head_with_raw(dataset_name)
        if state is None:
            return None
        return state[0], state[1]

    def create_dataset(
        self,
        dataset_name: str,
        description: str = "",
        *,
        exist_ok: bool = False,
        seed_readme: bool = True,
    ) -> HeadManifest:
        """Create a new dataset and optionally seed its first commit with a README.

        Writes ``head.json`` (so the dataset exists atomically), then when
        ``seed_readme`` is True makes the dataset's first commit a
        ``README.md`` rendered from ``description``. A crash between the two
        leaves a valid empty dataset, which is the pre-seed state. If another
        writer touches ``head.json`` between the seed's parent read and its
        CAS, the seed raises ``ConcurrentCommitError`` and the dataset exists
        without a README (the orphaned seed manifest is GC-reclaimable).
        """
        valid_name = validate_dataset_name(dataset_name)
        valid_desc = validate_description(description, error_cls=ValueError)
        manifest = HeadManifest(
            format_version=FORMAT_VERSION,
            dataset_name=valid_name,
            description=valid_desc,
            head=None,
            commit_count=0,
            updated_at=utc_now(),
        )
        raw = serialize_head_manifest(manifest)
        try:
            self.storage_backend.put_if_absent(head_key(valid_name), raw)
        except ObjectAlreadyExistsError:
            if not exist_ok:
                raise DatasetAlreadyExistsError(valid_name) from None
            existing = self.read_head(valid_name)
            if existing is None:
                raise ConcurrentCommitError(
                    valid_name,
                    expected_parent=None,
                    message=f"Dataset {valid_name!r} was deleted concurrently during creation",
                ) from None
            return existing[0]

        if not seed_readme:
            return manifest

        seed = self.commit(
            valid_name,
            "Initialize dataset README",
            add_files=[
                FileAddition(
                    README_PATH,
                    render_seed_readme(valid_name, valid_desc),
                    content_type="text/markdown",
                )
            ],
            tags=["init"],
            expected_parent=None,
        )
        return seed.head

    def update_description(self, dataset_name: str, description: str) -> HeadManifest:
        """Update dataset description via CAS on head.json without changing head/count."""
        valid_name = validate_dataset_name(dataset_name)
        valid_desc = validate_description(description, error_cls=ValueError)
        head_state = self.read_head(valid_name)
        if head_state is None:
            raise DatasetNotFoundError(valid_name)
        head_manifest, version = head_state
        updated = HeadManifest(
            format_version=FORMAT_VERSION,
            dataset_name=valid_name,
            description=valid_desc,
            head=head_manifest.head,
            commit_count=head_manifest.commit_count,
            updated_at=utc_now(),
        )
        raw = serialize_head_manifest(updated)
        try:
            self.storage_backend.put_if_match(head_key(valid_name), raw, version)
        except PreconditionFailedError:
            raise ConcurrentCommitError(
                valid_name, expected_parent=head_manifest.head
            ) from None
        return updated

    def delete_dataset(self, dataset_name: str, *, missing_ok: bool = False) -> None:
        """Delete head.json first, then remove commit manifests (blobs untouched)."""
        valid_name = validate_dataset_name(dataset_name)
        try:
            self.storage_backend.delete(head_key(valid_name), missing_ok=missing_ok)
        except ObjectNotFoundError:
            raise DatasetNotFoundError(valid_name) from None
        commit_keys = [
            info.path
            for info in self.storage_backend.list_prefix(commits_prefix(valid_name))
        ]
        if commit_keys:
            self.storage_backend.delete_many(commit_keys, missing_ok=True)

    def load_verified_commit(
        self, dataset_name: str, commit_hash: str
    ) -> CommitManifest:
        """Load and verify a commit manifest, consulting optional CommitCache first."""
        valid_name = validate_dataset_name(dataset_name)
        valid_hash = validate_sha256(commit_hash)

        if self.commit_cache is not None:
            try:
                cached = self.commit_cache.get_commit(
                    self.storage_backend.root_uri, valid_name, valid_hash
                )
                if cached is not None:
                    return cached
            except Exception as exc:
                logger.warning(
                    "CommitCache.get_commit failed for {!r}/{!r}: {}",
                    valid_name,
                    valid_hash[:8],
                    type(exc).__name__,
                )

        try:
            resp = self.storage_backend.get_bytes(
                commit_key(valid_name, valid_hash),
                max_bytes=self.manifest_byte_limit,
            )
        except PayloadTooLargeError as exc:
            raise CorruptManifestError(
                f"Commit manifest {valid_hash[:8]!r} exceeds max_manifest_bytes"
            ) from exc

        manifest = parse_commit_manifest(
            resp.data, dataset_name=valid_name, expected_hash=valid_hash
        )
        if self.commit_cache is not None:
            try:
                self.commit_cache.put_commit(
                    self.storage_backend.root_uri, valid_name, resp.data, manifest
                )
            except Exception as exc:
                logger.warning(
                    "CommitCache.put_commit failed for {!r}/{!r}: {}",
                    valid_name,
                    valid_hash[:8],
                    type(exc).__name__,
                )
        return manifest

    def resolve_commit_ref(self, dataset_name: str, commit_ref: str) -> str:
        """Resolve a 64-char hash (O(1)) or unique 4–63-char reachable prefix."""
        valid_name = validate_dataset_name(dataset_name)
        if type(commit_ref) is not str or not COMMIT_REF_RE.fullmatch(commit_ref):
            raise ValueError(
                f"Commit reference must be 4-64 lowercase hex characters: {commit_ref!r}"
            )
        if len(commit_ref) == 64:
            return commit_ref

        matches: list[str] = []
        try:
            for commit in self.iter_history(valid_name):
                if commit.hash.startswith(commit_ref):
                    matches.append(commit.hash)
        except DatasetNotFoundError:
            raise CommitNotFoundError(valid_name, commit_ref) from None

        if not matches:
            raise CommitNotFoundError(valid_name, commit_ref)
        if len(matches) > 1:
            raise AmbiguousCommitError(commit_ref, tuple(matches))
        return matches[0]

    def get_commit(self, dataset_name: str, commit_ref: str) -> CommitManifest:
        """Resolve commit_ref and return the verified CommitManifest."""
        valid_name = validate_dataset_name(dataset_name)
        full_hash = self.resolve_commit_ref(valid_name, commit_ref)
        try:
            return self.load_verified_commit(valid_name, full_hash)
        except ObjectNotFoundError:
            raise CommitNotFoundError(valid_name, full_hash) from None

    def iter_history(
        self,
        dataset_name: str,
        *,
        start_ref: str | None = None,
        limit: int | None = None,
    ) -> Iterator[CommitManifest]:
        """Validate inputs and resolve start eagerly, then yield commits newest-first."""
        valid_name = validate_dataset_name(dataset_name)
        if limit is not None and (type(limit) is not int or limit < 0):
            raise ValueError("limit must be an int >= 0 or None")

        if start_ref is None:
            head_state = self.read_head(valid_name)
            if head_state is None:
                raise DatasetNotFoundError(valid_name)
            start_hash = head_state[0].head
            started_from_head = True
        else:
            start_hash = self.resolve_commit_ref(valid_name, start_ref)
            started_from_head = False

        def history_gen() -> Iterator[CommitManifest]:
            if start_hash is None or limit == 0:
                return
            visited: set[str] = set()
            current_hash: str | None = start_hash
            step = 0
            while current_hash is not None and (limit is None or step < limit):
                if current_hash in visited:
                    raise CorruptManifestError(
                        f"Cycle detected in parent_hash chain at {current_hash!r}"
                    )
                visited.add(current_hash)
                try:
                    commit = self.load_verified_commit(valid_name, current_hash)
                except ObjectNotFoundError:
                    if step == 0 and not started_from_head:
                        raise CommitNotFoundError(valid_name, current_hash) from None
                    raise CorruptManifestError(
                        f"Missing commit manifest {current_hash!r} in history of {valid_name!r}"
                    ) from None
                yield commit
                step += 1
                current_hash = commit.parent_hash

        return history_gen()

    def commit(
        self,
        dataset_name: str,
        message: str,
        *,
        add_files: Sequence[FileAddition] = (),
        remove_files: Sequence[str] = (),
        metadata: Mapping[str, Any] | None = None,
        tags: Sequence[str] = (),
        expected_parent: str | None | UnsetType = UNSET,
        skip_if_no_changes: bool = False,
    ) -> CommitResult:
        """Execute the 3-step crash-safe commit protocol with CAS concurrency."""
        # --- Rule 1: Upfront validation (zero I/O) ---
        valid_name = validate_dataset_name(dataset_name)
        valid_msg = validate_message(message, error_cls=ValueError)
        if not add_files and not remove_files:
            raise EmptyCommitError(
                "Commit requires at least one entry in add_files or remove_files"
            )

        normalized_adds: list[tuple[str, FileAddition]] = []
        seen_add_folded: set[str] = set()
        seen_add_exact: set[str] = set()
        for addition in add_files:
            norm_path = normalize_logical_path(addition.logical_path)
            folded = norm_path.casefold()
            if folded in seen_add_folded:
                raise InvalidPathError(
                    f"Duplicate case-folded logical path in add_files: {norm_path!r}"
                )
            seen_add_folded.add(folded)
            seen_add_exact.add(norm_path)
            validate_content_type(addition.content_type, error_cls=ValueError)
            validate_metadata_mapping(
                addition.metadata,
                max_depth=29,
                label=f"FileAddition.metadata[{norm_path!r}]",
            )
            normalized_adds.append((norm_path, addition))

        normalized_removes: list[str] = []
        seen_rem_exact: set[str] = set()
        for rm_path in remove_files:
            norm_rm = normalize_logical_path(rm_path)
            if norm_rm in seen_rem_exact:
                raise InvalidPathError(
                    f"Duplicate logical path in remove_files: {norm_rm!r}"
                )
            if norm_rm in seen_add_exact:
                raise ValueError(
                    f"Path {norm_rm!r} cannot appear in both add_files and remove_files"
                )
            seen_rem_exact.add(norm_rm)
            normalized_removes.append(norm_rm)

        deduped_tags: list[str] = []
        seen_tags: set[str] = set()
        for raw_tag in tags:
            valid_tag = validate_tag(raw_tag, error_cls=ValueError)
            if valid_tag not in seen_tags:
                seen_tags.add(valid_tag)
                deduped_tags.append(valid_tag)

        commit_meta_dict = (
            validate_metadata_mapping(metadata, max_depth=31, label="commit metadata")
            if metadata is not None
            else {}
        )

        if not isinstance(expected_parent, UnsetType) and expected_parent is not None:
            validate_sha256(expected_parent)

        # --- Rule 2: Read parent head & precheck paths ---
        head_state = self.read_head_with_raw(valid_name)
        if head_state is None:
            head_exists = False
            parent_hash: str | None = None
            head_version: ObjectVersion | None = None
            raw_head_bytes: bytes | None = None
            prior_head_manifest: HeadManifest | None = None
            prior_count = 0
            prior_desc = ""
        else:
            prior_head_manifest, head_version, raw_head_bytes = head_state
            head_exists = True
            parent_hash = prior_head_manifest.head
            prior_count = prior_head_manifest.commit_count
            prior_desc = prior_head_manifest.description

        if (
            not isinstance(expected_parent, UnsetType)
            and parent_hash != expected_parent
        ):
            raise ConcurrentCommitError(valid_name, expected_parent=expected_parent)

        parent_commit: CommitManifest | None = None
        if parent_hash is not None:
            try:
                parent_commit = self.get_commit(valid_name, parent_hash)
            except CommitNotFoundError as exc:
                raise CorruptManifestError(
                    f"Head points to missing commit manifest {parent_hash!r}"
                ) from exc
            next_files: dict[str, FileEntry] = dict(parent_commit.files)
        else:
            next_files = {}

        for norm_rm in normalized_removes:
            if norm_rm not in next_files:
                raise CommitFileNotFoundError(valid_name, norm_rm)
            del next_files[norm_rm]

        # Sequential pre-upload collision check
        candidate_keys = set(next_files.keys())
        for norm_path, _ in normalized_adds:
            check_sequential_path_addition(candidate_keys, norm_path)

        # --- Step 1: Upload blobs ---
        uploaded_blobs = 0
        deduplicated_blobs = 0
        for norm_path, addition in normalized_adds:
            blob_ref = self.blobs.put_blob(addition.source)
            if blob_ref.deduplicated:
                deduplicated_blobs += 1
            else:
                uploaded_blobs += 1

            content_type = addition.content_type
            if content_type is None:
                guessed = mimetypes.guess_type(norm_path, strict=False)[0]
                if guessed is not None:
                    try:
                        content_type = validate_content_type(
                            guessed, error_cls=ValueError
                        )
                    except ValueError:
                        content_type = None

            next_files[norm_path] = FileEntry(
                hash=blob_ref.hash,
                size=blob_ref.size,
                content_type=content_type,
                metadata=freeze_json_value(dict(addition.metadata)),
            )

        # Optional CAS-verified skip_if_no_changes short-circuit
        if (
            skip_if_no_changes
            and parent_commit is not None
            and prior_head_manifest is not None
            and head_version is not None
            and raw_head_bytes is not None
        ):
            next_jcs = dumps_jcs(
                {p: file_entry_to_payload(e) for p, e in next_files.items()}
            )
            parent_jcs = dumps_jcs(
                {p: file_entry_to_payload(e) for p, e in parent_commit.files.items()}
            )
            if next_jcs == parent_jcs:
                try:
                    self.storage_backend.put_if_match(
                        head_key(valid_name), raw_head_bytes, head_version
                    )
                except PreconditionFailedError:
                    raise ConcurrentCommitError(
                        valid_name, expected_parent=parent_hash
                    ) from None
                return CommitResult(
                    manifest=parent_commit,
                    head=prior_head_manifest,
                    skipped=True,
                    uploaded_blobs=uploaded_blobs,
                    deduplicated_blobs=deduplicated_blobs,
                )

        # --- Step 2: Build and write immutable commit manifest ---
        now_utc = utc_now()
        frozen_meta = freeze_json_value(commit_meta_dict)
        frozen_files = MappingProxyType(dict(sorted(next_files.items())))
        provisional = CommitManifest(
            format_version=FORMAT_VERSION,
            dataset_name=valid_name,
            hash="0" * 64,
            parent_hash=parent_hash,
            message=valid_msg,
            timestamp=now_utc,
            tags=tuple(deduped_tags),
            metadata=frozen_meta,
            files=frozen_files,
        )
        payload_without_hash = commit_manifest_to_payload(
            provisional, include_hash=False
        )
        commit_hash = compute_commit_hash(payload_without_hash)
        manifest = CommitManifest(
            format_version=FORMAT_VERSION,
            dataset_name=valid_name,
            hash=commit_hash,
            parent_hash=parent_hash,
            message=valid_msg,
            timestamp=now_utc,
            tags=tuple(deduped_tags),
            metadata=frozen_meta,
            files=frozen_files,
        )
        manifest_bytes = serialize_commit_manifest(
            manifest, max_bytes=self.manifest_byte_limit
        )
        c_key = commit_key(valid_name, commit_hash)
        try:
            self.storage_backend.put_if_absent(c_key, manifest_bytes)
        except ObjectAlreadyExistsError:
            existing_resp = self.storage_backend.get_bytes(
                c_key, max_bytes=self.manifest_byte_limit
            )
            manifest = parse_commit_manifest(
                existing_resp.data,
                dataset_name=valid_name,
                expected_hash=commit_hash,
            )
            manifest_bytes = existing_resp.data

        # --- Step 3: Atomic CAS update of head.json ---
        new_head = HeadManifest(
            format_version=FORMAT_VERSION,
            dataset_name=valid_name,
            description=prior_desc,
            head=commit_hash,
            commit_count=prior_count + 1,
            updated_at=now_utc,
        )
        head_bytes = serialize_head_manifest(new_head)
        if head_exists:
            assert head_version is not None
            try:
                self.storage_backend.put_if_match(
                    head_key(valid_name), head_bytes, head_version
                )
            except PreconditionFailedError:
                raise ConcurrentCommitError(
                    valid_name, expected_parent=parent_hash
                ) from None
        else:
            try:
                self.storage_backend.put_if_absent(head_key(valid_name), head_bytes)
            except ObjectAlreadyExistsError:
                raise ConcurrentCommitError(valid_name, expected_parent=None) from None

        if self.commit_cache is not None:
            try:
                self.commit_cache.put_commit(
                    self.storage_backend.root_uri,
                    valid_name,
                    manifest_bytes,
                    manifest,
                )
            except Exception as exc:
                logger.warning(
                    "CommitCache.put_commit failed for {!r}/{!r}: {}",
                    valid_name,
                    commit_hash[:8],
                    type(exc).__name__,
                )

        return CommitResult(
            manifest=manifest,
            head=new_head,
            skipped=False,
            uploaded_blobs=uploaded_blobs,
            deduplicated_blobs=deduplicated_blobs,
        )
