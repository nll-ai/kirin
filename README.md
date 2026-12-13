# kirin

Linear, content-addressed file versioning for Python across local disks,
cloud object stores (`s3://`, `gs://`, `az://`, `file://`, `memory://`),
and HTTPS storage proxies (`HttpProxyBackend`).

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

## Authentication & Storage Presets (`kirin.auth`)

Core Kirin stays free of cloud SDKs and CLI dependencies. Use `kirin.auth` for
CLI-free, S3-compatible, enterprise SSO, or locked-down network setups:

- **S3-compatible presets**: `r2_options`, `minio_options`, `b2_options`, and
  `s3_compatible_options`.
- **Enterprise credential vending**: `HttpCredentialProvider` (HTTPS token
  broker) and `CommandCredentialProvider` (`shell=False` helper compatible with
  AWS `credential_process`, 1Password CLI, and Vault CLI).
- **Optional cloud SDK extras**: `kirin[aws]` (`aws_boto3_provider`),
  `kirin[gcp]` (`google_auth_provider`), `kirin[azure]`
  (`azure_identity_provider`), or `kirin[all-auth]`.
- **Locked-down networks**: `HttpProxyBackend` implements `StorageBackend` over
  Kirin Wire Protocol v1 with zero cloud credentials on client machines.

## Agent Skill

Kirin ships a coding-agent skill (`SKILL.md`) inside the package, so
`pip install kirin` installs it too. Skill loaders that scan
`<site-packages>/skills/*/SKILL.md` pick it up automatically; from Python:

```python
import kirin
kirin.skill_path()  # path to the bundled SKILL.md
```

It covers the five objects, the six non-negotiable rules, the per-dataset
`README.md` loop, common tasks, and reproducing a result from a pinned commit.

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
- [Authentication & Remote Proxy LLD](docs/designs/auth/LLD.md)
