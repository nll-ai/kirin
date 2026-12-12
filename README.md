# kirin

Linear, content-addressed file versioning for Python across local disks and
cloud object stores (`s3://`, `gs://`, `az://`, `file://`, `memory://`).

## Design Principles

- **Linear history**: immutable file snapshots per dataset with no branches or
  merges.
- **Content-addressed storage**: hash-only blobs (`blobs/<h[:2]>/<h[2:]>`),
  immutable RFC 8785 (JCS)-hashed commit manifests, and compare-and-swap
  `head.json` updates.
- **Streaming I/O and verified local caching**: chunked SHA-256 hashing and
  transfers, with an owner-private (`0o700`/`0o600`) local cache and
  copy-on-write reflink materialization.
- **Minimal dependencies**: core runtime depends strictly on `obstore`,
  `loguru`, and the Python 3.13+ standard library.

## Quick Start

```python
from pathlib import Path
from kirin import Catalog

catalog = Catalog("/path/to/store")  # or s3://{{ bucket_name }}/prefix
ds = catalog.create_dataset("{{ dataset_name }}", description="Training data")

result = ds.commit(
    "Initial snapshot",
    add_files={"raw/data.csv": Path("/path/to/data.csv")},
    metadata={"source": "export"},
    tags=["v1"],
)

with ds.local_files() as files:
    local_path = files["raw/data.csv"]
    text = local_path.read_text()
```

## Development

```bash
pixi install
pixi run -e tests pytest
pixi run -e tests ruff check kirin tests
```

## Design Documents

- [High-Level Design](docs/high-level-design.md)
- [Storage Backend LLD](docs/designs/storage-backend/LLD.md)
- [Commit Engine LLD](docs/designs/commit-engine/LLD.md)
- [Local Cache LLD](docs/designs/local-cache/LLD.md)
- [Python Library API LLD](docs/designs/python-api/LLD.md)
