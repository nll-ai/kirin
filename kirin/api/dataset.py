"""Dataset public facade with attached/detached state machine and add_files normalization.

@spec API-CAT-004, API-CAT-005, API-CAT-006, API-CAT-010, API-CAT-020,
      API-CAT-021, API-CAT-022, API-CAT-023, API-CAT-024, API-CAT-025,
      API-CAT-026, API-CAT-027, API-CAT-028, API-CAT-029, API-CAT-030,
      API-CAT-031, API-CAT-032, API-CAT-033, API-CAT-034, API-CAT-035,
      API-CAT-036, API-CAT-037, API-CAT-038, API-CAT-044
"""

from __future__ import annotations

import io
from collections.abc import Iterator, Mapping, Sequence
from contextlib import AbstractContextManager
from pathlib import Path
from types import MappingProxyType
from typing import Any, BinaryIO, Literal, TextIO, TypeAlias

from kirin.api.commit import Commit, File
from kirin.cache.materialize import LocalFileView
from kirin.cache.store import LocalCache, default_cache_enabled
from kirin.cache.types import (
    CacheConfig,
    LinkMode,
    MaterializeReport,
    ViewLinkMode,
)
from kirin.engine.blobs import BlobStore
from kirin.engine.commits import CommitEngine, diff_commits
from kirin.engine.types import (
    UNSET,
    CommitDiff,
    CommitResult,
    FileAddition,
    UnsetType,
)
from kirin.exceptions import (
    CommitFileNotFoundError,
    CommitNotFoundError,
    CorruptManifestError,
    DatasetNotFoundError,
    DetachedHeadError,
    InvalidPathError,
)
from kirin.query import MetadataPredicate
from kirin.query import find_commits as query_find_commits
from kirin.storage.layout import normalize_logical_path, validate_dataset_name
from kirin.storage.manifests import COMMIT_MAX_BYTES, HeadManifest
from kirin.storage.obstore_backend import resolve_backend
from kirin.storage.types import DEFAULT_BUFFER_SIZE, DEFAULT_CHUNK_SIZE

FileSource: TypeAlias = Path | str | bytes | BinaryIO
AddFilesInput: TypeAlias = (
    Mapping[str, FileSource] | Sequence[Path | str | FileAddition]
)
CacheOption: TypeAlias = bool | CacheConfig | LocalCache | None
RootInput: TypeAlias = Any


def resolve_cache_option(cache: CacheOption, root_uri: str) -> LocalCache | None:
    """Resolve user cache argument against default_cache_enabled(root_uri)."""
    if cache is None:
        return LocalCache(CacheConfig()) if default_cache_enabled(root_uri) else None
    if type(cache) is bool:
        return LocalCache(CacheConfig()) if cache else None
    if isinstance(cache, CacheConfig):
        return LocalCache(cache)
    if isinstance(cache, LocalCache):
        return cache
    raise TypeError(
        f"cache must be None, bool, CacheConfig, or LocalCache; got {type(cache).__name__}"
    )


def validate_stream_or_source(value: Any) -> Path | bytes | BinaryIO:
    """Validate and convert one Mapping value or FileAddition source.

    A ``str`` is always a local filesystem path, never file contents. Passing
    file contents as a ``str`` is the single most common agent mistake (it
    would otherwise surface as a baffling ``FileNotFoundError`` whose
    "filename" is the contents), so strings that cannot be paths raise
    ``TypeError`` with the fix spelled out.
    """
    if isinstance(value, str):
        if "\n" in value or "\r" in value or "\x00" in value:
            raise TypeError(
                "add_files str values are local file paths, never file contents; "
                "encode text with .encode('utf-8') or write it to a file first"
            )
        return Path(value)
    if isinstance(value, (Path, bytes)):
        return value
    if isinstance(value, io.TextIOBase):
        raise TypeError(
            "Text-mode streams (io.TextIOBase) are not supported; "
            "open files in binary mode ('rb') or pass bytes"
        )
    if callable(getattr(value, "read", None)):
        return value  # type: ignore[return-value]
    raise TypeError(
        f"Unsupported add_files source type {type(value).__name__}; "
        "expected Path, str (file path), bytes, or readable binary stream"
    )


def normalize_add_files(
    add_files: AddFilesInput | None,
) -> tuple[FileAddition, ...]:
    """Convert ergonomic add_files input into explicit FileAddition tuples."""
    if add_files is None:
        return ()
    if isinstance(add_files, (str, bytes)):
        raise TypeError(
            "add_files must be a Mapping or Sequence of paths/FileAdditions, "
            "not a bare str or bytes"
        )
    if isinstance(add_files, Mapping):
        if not add_files:
            return ()
        out: list[FileAddition] = []
        for key, value in add_files.items():
            if type(key) is not str:
                raise TypeError(
                    f"add_files mapping keys must be str, got {type(key).__name__}"
                )
            src = validate_stream_or_source(value)
            out.append(FileAddition(logical_path=key, source=src))
        return tuple(out)
    if isinstance(add_files, Sequence):
        if not add_files:
            return ()
        seen_names: set[str] = set()
        out = []
        for item in add_files:
            if isinstance(item, FileAddition):
                if isinstance(item.source, (str, io.TextIOBase)) or not (
                    isinstance(item.source, (Path, bytes))
                    or callable(getattr(item.source, "read", None))
                ):
                    raise TypeError(
                        f"Unsupported FileAddition.source type {type(item.source).__name__}; "
                        "expected Path, bytes, or readable binary stream"
                    )
                out.append(item)
            elif isinstance(item, (Path, str)):
                if isinstance(item, str) and item == "":
                    raise InvalidPathError("File path in add_files cannot be empty")
                p = Path(item)
                if not p.name:
                    raise InvalidPathError(
                        f"Path {item!r} has an empty basename; use a Mapping or FileAddition"
                    )
                if p.name in seen_names:
                    raise InvalidPathError(
                        f"Duplicate basename {p.name!r} in add_files sequence "
                        f"(from {item!r}); use a Mapping for nested logical paths"
                    )
                seen_names.add(p.name)
                out.append(FileAddition(logical_path=p.name, source=p))
            else:
                raise TypeError(
                    f"Unsupported item type in add_files: {type(item).__name__}; "
                    "Kirin accepts Path, str (file path), or FileAddition only"
                )
        return tuple(out)
    raise TypeError(
        f"add_files must be a Mapping, Sequence, or None; got {type(add_files).__name__}"
    )


class Dataset:
    """Linear-history dataset facade with explicit attached vs. detached checkout state."""

    def __init__(
        self,
        root: RootInput,
        name: str,
        *,
        storage_options: Mapping[str, Any] | None = None,
        cache: CacheOption = None,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        max_manifest_bytes: int = COMMIT_MAX_BYTES,
    ) -> None:
        valid_name = validate_dataset_name(name)
        backend = resolve_backend(root, storage_options=storage_options)
        local_cache = resolve_cache_option(cache, backend.root_uri)
        blob_store = BlobStore(backend, chunk_size=chunk_size)
        engine = CommitEngine(
            backend,
            blob_store=blob_store,
            commit_cache=local_cache,
            max_manifest_bytes=max_manifest_bytes,
        )
        self.init_state(
            name=valid_name,
            engine=engine,
            cache=local_cache,
            initial_head=UNSET,
        )

    def init_state(
        self,
        *,
        name: str,
        engine: CommitEngine,
        cache: LocalCache | None,
        initial_head: HeadManifest | None | UnsetType,
    ) -> None:
        """Initialize shared Dataset state without performing repository writes."""
        self.dataset_name = name
        self.engine = engine
        self.local_cache = cache
        self.detached_flag: bool = False
        self.active_commit: Commit | None = None
        if isinstance(initial_head, UnsetType):
            self.head_loaded: bool = False
            self.observed_head: HeadManifest | None = None
        else:
            self.head_loaded = True
            self.observed_head = initial_head

    @classmethod
    def from_components(
        cls,
        name: str,
        engine: CommitEngine,
        *,
        cache: LocalCache | None = None,
        initial_head: HeadManifest | None | UnsetType = UNSET,
    ) -> Dataset:
        """Trusted in-process factory sharing an existing CommitEngine and LocalCache."""
        valid_name = validate_dataset_name(name)
        inst = cls.__new__(cls)
        inst.init_state(
            name=valid_name,
            engine=engine,
            cache=cache,
            initial_head=initial_head,
        )
        return inst

    def wrap_manifest(self, manifest: Any) -> Commit:
        """Wrap a verified CommitManifest in an immutable Commit facade."""
        return Commit.from_manifest(
            manifest,
            self.engine.blob_store,
            cache=self.local_cache,
            root_uri=self.engine.backend.root_uri,
        )

    def load_live_head_commit(self, head_hash: str) -> Commit:
        """Load commit referenced by a live head.head (missing -> CorruptManifestError)."""
        try:
            manifest = self.engine.get_commit(self.dataset_name, head_hash)
        except CommitNotFoundError as exc:
            raise CorruptManifestError(
                f"Live head for dataset {self.dataset_name!r} points to missing "
                f"commit {head_hash!r}"
            ) from exc
        return self.wrap_manifest(manifest)

    # --- Identity & state ---

    @property
    def name(self) -> str:
        """Validated dataset name."""
        return self.dataset_name

    @property
    def root_uri(self) -> str:
        """Sanitized catalog root URI."""
        return self.engine.backend.root_uri

    @property
    def is_detached(self) -> bool:
        """Return True when pinned to an explicit checkout(commit_ref)."""
        return self.detached_flag

    @property
    def description(self) -> str:
        """Dataset description (lazily loads head.json if not yet loaded)."""
        if not self.head_loaded:
            self.refresh()
        return self.observed_head.description if self.observed_head is not None else ""

    @property
    def current_commit(self) -> Commit | None:
        """Active Commit (pinned commit when detached, else latest observed commit)."""
        if self.detached_flag:
            return self.active_commit
        if not self.head_loaded:
            self.refresh()
        if self.observed_head is None or self.observed_head.head is None:
            return None
        if (
            self.active_commit is None
            or self.active_commit.hash != self.observed_head.head
        ):
            self.active_commit = self.load_live_head_commit(self.observed_head.head)
        return self.active_commit

    @property
    def files(self) -> Mapping[str, File]:
        """Sorted immutable mapping of logical path -> File on current_commit."""
        commit = self.current_commit
        if commit is None:
            return MappingProxyType({})
        return commit.files

    # --- Lifecycle & metadata ---

    def exists(self) -> bool:
        """Return True iff datasets/<name>/head.json exists."""
        return self.engine.dataset_exists(self.dataset_name)

    def latest_commit(self) -> Commit | None:
        """Read fresh head.json without mutating attached/detached checkout state."""
        head_state = self.engine.read_head(self.dataset_name)
        if head_state is None or head_state[0].head is None:
            return None
        return self.load_live_head_commit(head_state[0].head)

    def refresh(self) -> Commit | None:
        """Re-read head.json from storage, updating attached state or detached description."""
        head_state = self.engine.read_head(self.dataset_name)
        self.head_loaded = True
        if head_state is None:
            self.observed_head = None
            if not self.detached_flag:
                self.active_commit = None
                return None
            return self.active_commit

        head_manifest = head_state[0]
        self.observed_head = head_manifest
        if self.detached_flag:
            return self.active_commit

        if head_manifest.head is None:
            self.active_commit = None
            return None
        if self.active_commit is None or self.active_commit.hash != head_manifest.head:
            self.active_commit = self.load_live_head_commit(head_manifest.head)
        return self.active_commit

    def update_description(self, description: str) -> None:
        """Update dataset description via CAS (raises DetachedHeadError while detached)."""
        if self.detached_flag:
            pinned = self.active_commit.hash if self.active_commit is not None else ""
            raise DetachedHeadError(self.dataset_name, pinned)
        new_head = self.engine.update_description(self.dataset_name, description)
        self.head_loaded = True
        self.observed_head = new_head
        if self.active_commit is not None and self.active_commit.hash != new_head.head:
            self.active_commit = None

    # --- Linear versioning ---

    def commit(
        self,
        message: str,
        *,
        add_files: AddFilesInput | None = None,
        remove_files: Sequence[str] = (),
        metadata: Mapping[str, Any] | None = None,
        tags: Sequence[str] = (),
        expected_parent: str | None | UnsetType = UNSET,
        skip_if_no_changes: bool = False,
    ) -> CommitResult:
        """Create a new linear commit (raises DetachedHeadError while detached)."""
        if self.detached_flag:
            pinned = self.active_commit.hash if self.active_commit is not None else ""
            raise DetachedHeadError(self.dataset_name, pinned)

        additions = normalize_add_files(add_files)

        if not isinstance(expected_parent, UnsetType):
            effective_parent: str | None | UnsetType = expected_parent
        elif self.head_loaded and self.observed_head is not None:
            effective_parent = self.observed_head.head
        else:
            effective_parent = UNSET

        result = self.engine.commit(
            self.dataset_name,
            message,
            add_files=additions,
            remove_files=remove_files,
            metadata=metadata,
            tags=tags,
            expected_parent=effective_parent,
            skip_if_no_changes=skip_if_no_changes,
        )
        self.head_loaded = True
        self.observed_head = result.head
        self.active_commit = self.wrap_manifest(result.manifest)
        return result

    def checkout(self, commit_ref: str | None = None) -> Commit | None:
        """Checkout commit_ref (detached) or None (re-attach to live HEAD)."""
        if commit_ref is None:
            head_state = self.engine.read_head(self.dataset_name)
            if head_state is None:
                raise DatasetNotFoundError(self.dataset_name)
            head_manifest = head_state[0]
            loaded_commit = (
                self.load_live_head_commit(head_manifest.head)
                if head_manifest.head is not None
                else None
            )
            # Mutate state only after reading and loading succeed
            self.detached_flag = False
            self.head_loaded = True
            self.observed_head = head_manifest
            self.active_commit = loaded_commit
            return loaded_commit

        commit = self.get_commit(commit_ref)
        self.detached_flag = True
        self.active_commit = commit
        return commit

    def get_commit(self, commit_ref: str) -> Commit:
        """Resolve full 64-char hash or 4–63-char prefix and return Commit."""
        manifest = self.engine.get_commit(self.dataset_name, commit_ref)
        return self.wrap_manifest(manifest)

    def iter_history(
        self,
        *,
        start_ref: str | None = None,
        limit: int | None = None,
    ) -> Iterator[Commit]:
        """Yield Commits newest-first (anchored at pinned commit when detached)."""
        if start_ref is None and self.detached_flag and self.active_commit is not None:
            effective_start: str | None = self.active_commit.hash
        else:
            effective_start = start_ref

        # Engine validates limit and resolves start eagerly before returning generator
        manifest_iter = self.engine.iter_history(
            self.dataset_name, start_ref=effective_start, limit=limit
        )

        def commit_gen() -> Iterator[Commit]:
            for manifest in manifest_iter:
                yield self.wrap_manifest(manifest)

        return commit_gen()

    def history(
        self,
        *,
        start_ref: str | None = None,
        limit: int | None = None,
    ) -> list[Commit]:
        """Return list of Commits newest-first."""
        return list(self.iter_history(start_ref=start_ref, limit=limit))

    def compare_commits(self, older_ref: str, newer_ref: str) -> CommitDiff:
        """Resolve both refs and return pure CommitDiff."""
        older = self.get_commit(older_ref)
        newer = self.get_commit(newer_ref)
        return diff_commits(older.manifest, newer.manifest)

    def find_commits(
        self,
        *,
        tags: Sequence[str] | None = None,
        metadata_filter: MetadataPredicate | None = None,
        limit: int | None = None,
    ) -> list[Commit]:
        """Stream iter_history() lazily into kirin.query.find_commits()."""
        return query_find_commits(
            self.iter_history(),
            tags=tags,
            metadata_filter=metadata_filter,
            limit=limit,
        )

    # --- File access on current_commit ---

    def list_files(self) -> list[str]:
        """Return sorted logical file paths in current_commit."""
        commit = self.current_commit
        return commit.list_files() if commit is not None else []

    def has_file(self, path: str) -> bool:
        """Return True iff path exists in current_commit."""
        commit = self.current_commit
        return commit.has_file(path) if commit is not None else False

    def get_file(self, path: str) -> File | None:
        """Return File from current_commit, or None."""
        commit = self.current_commit
        return commit.get_file(path) if commit is not None else None

    def read_bytes(self, path: str, *, max_bytes: int | None = None) -> bytes:
        """Read verified file bytes from current_commit."""
        commit = self.current_commit
        if commit is None:
            norm = normalize_logical_path(path)
            raise CommitFileNotFoundError(self.dataset_name, norm)
        return commit.read_bytes(path, max_bytes=max_bytes)

    def read_text(
        self,
        path: str,
        encoding: str = "utf-8",
        *,
        max_bytes: int | None = None,
    ) -> str:
        """Read verified file text from current_commit."""
        commit = self.current_commit
        if commit is None:
            norm = normalize_logical_path(path)
            raise CommitFileNotFoundError(self.dataset_name, norm)
        return commit.read_text(path, encoding=encoding, max_bytes=max_bytes)

    def open_file(
        self,
        path: str,
        mode: Literal["rb", "r"] = "rb",
        *,
        encoding: str = "utf-8",
        verify: bool = True,
        buffer_size: int = DEFAULT_BUFFER_SIZE,
    ) -> AbstractContextManager[BinaryIO | TextIO]:
        """Open a file from current_commit."""
        commit = self.current_commit
        if commit is None:
            norm = normalize_logical_path(path)
            raise CommitFileNotFoundError(self.dataset_name, norm)
        return commit.open_file(
            path,
            mode=mode,
            encoding=encoding,
            verify=verify,
            buffer_size=buffer_size,
        )

    def download_file(
        self,
        path: str,
        dest_path: str | Path,
        *,
        overwrite: bool = False,
    ) -> Path:
        """Download and verify a file from current_commit to dest_path."""
        commit = self.current_commit
        if commit is None:
            norm = normalize_logical_path(path)
            raise CommitFileNotFoundError(self.dataset_name, norm)
        return commit.download_file(path, dest_path, overwrite=overwrite)

    def materialize(
        self,
        dest_dir: str | Path,
        *,
        paths: Sequence[str] | None = None,
        link_mode: LinkMode = "auto",
        overwrite: bool = False,
    ) -> MaterializeReport:
        """Materialize current_commit into dest_dir."""
        commit = self.current_commit
        if commit is None:
            raise CommitNotFoundError(self.dataset_name, "HEAD")
        return commit.materialize(
            dest_dir, paths=paths, link_mode=link_mode, overwrite=overwrite
        )

    def local_files(self, *, link_mode: ViewLinkMode = "auto") -> LocalFileView:
        """Return LocalFileView context manager for current_commit."""
        commit = self.current_commit
        if commit is None:
            raise CommitNotFoundError(self.dataset_name, "HEAD")
        return commit.local_files(link_mode=link_mode)

    def __repr__(self) -> str:
        return (
            f"Dataset(name={self.dataset_name!r}, root_uri={self.root_uri!r}, "
            f"detached={self.detached_flag})"
        )
