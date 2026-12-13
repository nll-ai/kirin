"""Catalog public entry point and cache-option resolver.

@spec API-CAT-001, API-CAT-002, API-CAT-003, API-CAT-010, API-CAT-011,
      API-CAT-012, API-CAT-013, API-CAT-014, API-CAT-015, API-CAT-016,
      API-CAT-017, API-CAT-018, API-CAT-040, API-CAT-041, API-CAT-042,
      API-CAT-043
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import timedelta
from typing import Any

from kirin.api.dataset import CacheOption, Dataset, RootInput, resolve_cache_option
from kirin.cache.store import LocalCache
from kirin.engine.blobs import BlobStore
from kirin.engine.commits import CommitEngine
from kirin.engine.gc import GarbageCollector
from kirin.engine.types import GCReport
from kirin.exceptions import DatasetNotFoundError, InvalidPathError
from kirin.storage.backend import StorageBackend
from kirin.storage.diagnostics import verify_cas_support
from kirin.storage.layout import validate_dataset_name
from kirin.storage.manifests import COMMIT_MAX_BYTES
from kirin.storage.obstore_backend import resolve_backend
from kirin.storage.types import DEFAULT_CHUNK_SIZE


def resolve_cache(cache: CacheOption, root_uri: str) -> LocalCache | None:
    """Resolve user cache argument against default_cache_enabled(root_uri)."""
    return resolve_cache_option(cache, root_uri)


class Catalog:
    """Thread-safe entry point managing datasets under one catalog root."""

    def __init__(
        self,
        root: RootInput,
        *,
        storage_options: Mapping[str, Any] | None = None,
        cache: CacheOption = None,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        max_manifest_bytes: int = COMMIT_MAX_BYTES,
    ) -> None:
        backend = resolve_backend(root, storage_options=storage_options)
        local_cache = resolve_cache(cache, backend.root_uri)
        blob_store = BlobStore(backend, chunk_size=chunk_size)
        engine = CommitEngine(
            backend,
            blob_store=blob_store,
            commit_cache=local_cache,
            max_manifest_bytes=max_manifest_bytes,
        )
        self.storage_backend = backend
        self.local_cache = local_cache
        self.engine = engine
        self.collector = GarbageCollector(backend, commit_engine=engine)

    @property
    def root_uri(self) -> str:
        """Sanitized, canonical root URI for this catalog."""
        return self.storage_backend.root_uri

    @property
    def backend(self) -> StorageBackend:
        """Underlying StorageBackend (trusted same-principal surface)."""
        return self.storage_backend

    @property
    def cache(self) -> LocalCache | None:
        """Configured LocalCache instance, or None when caching is disabled."""
        return self.local_cache

    def datasets(self) -> list[str]:
        """Return sorted names of existing datasets in this catalog."""
        return self.engine.list_datasets()

    def has_dataset(self, name: str) -> bool:
        """Validate name and return True iff dataset exists."""
        valid = validate_dataset_name(name)
        return self.engine.dataset_exists(valid)

    def __len__(self) -> int:
        return len(self.datasets())

    def __contains__(self, name: object) -> bool:
        if type(name) is not str:
            return False
        try:
            valid = validate_dataset_name(name)
        except (TypeError, InvalidPathError):
            return False
        return self.engine.dataset_exists(valid)

    def create_dataset(
        self,
        name: str,
        description: str = "",
        *,
        exist_ok: bool = False,
        seed_readme: bool = True,
    ) -> Dataset:
        """Create a dataset (with a seeded README.md) and return an attached handle."""
        head = self.engine.create_dataset(
            name, description=description, exist_ok=exist_ok, seed_readme=seed_readme
        )
        return Dataset.from_components(
            head.dataset_name,
            self.engine,
            cache=self.local_cache,
            initial_head=head,
        )

    def get_dataset(
        self,
        name: str,
        *,
        create_if_missing: bool = False,
    ) -> Dataset:
        """Open an existing dataset (zero writes) or create it when create_if_missing=True."""
        if create_if_missing:
            return self.create_dataset(name, exist_ok=True)
        valid = validate_dataset_name(name)
        head_state = self.engine.read_head(valid)
        if head_state is None:
            raise DatasetNotFoundError(valid)
        return Dataset.from_components(
            valid,
            self.engine,
            cache=self.local_cache,
            initial_head=head_state[0],
        )

    def delete_dataset(self, name: str, *, missing_ok: bool = False) -> None:
        """Delete a dataset's head.json and commit manifests (shared blobs remain)."""
        self.engine.delete_dataset(name, missing_ok=missing_ok)

    def gc(
        self,
        *,
        older_than: timedelta = timedelta(hours=24),
        dry_run: bool = True,
        delete_orphan_commits: bool = True,
    ) -> GCReport:
        """Run catalog-scoped fail-closed garbage collection (requires write quiescence)."""
        return self.collector.collect(
            older_than=older_than,
            dry_run=dry_run,
            delete_orphan_commits=delete_orphan_commits,
        )

    def verify_cas(self) -> None:
        """Run backend conditional-write and abort-on-error diagnostic self-test."""
        verify_cas_support(self.storage_backend)

    def __repr__(self) -> str:
        return f"Catalog(root_uri={self.root_uri!r})"
