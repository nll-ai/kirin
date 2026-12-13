---
name: kirin
description: >-
  Version collections of data files with Kirin, a Python library that gives a
  dataset a git-like linear history on local disk or cloud object stores
  (s3://, gs://, az://, R2, MinIO) with content-addressed deduplication. Use
  when the task is to save, version, diff, check out, or reproduce tabular or
  binary data artifacts; to keep a per-dataset README of how the data came to
  be; or to pin a training set so a result can be recreated later. Not for
  source code — use git for that.
---

# Kirin for coding agents

Kirin does for **data** what git does for code: every `commit()` snapshots a
set of files immutably, and history is a straight line you can walk back
through. Nothing is overwritten in place. Every file is stored by its SHA-256
hash, so identical content is stored once and every later read is verified.

Install with `pip install kirin` (or `uv add kirin`). In this repo run Python
through `pixi run`.

## First correct commit

```python
from kirin import Catalog

catalog = Catalog("/path/to/store")            # or s3://bucket/prefix
ds = catalog.create_dataset("churn", description="Customer churn features")
result = ds.commit(
    "Add Q4 features",
    add_files={"raw/q4.parquet": q4_path, "README.md": readme.encode("utf-8")},
)
ds.files                                        # {"README.md": File, "raw/q4.parquet": File}
ds.read_text("README.md")                       # the dataset's "why"
ds.history()                                    # newest first, list[Commit]
```

`readme` is the seeded placeholder rewritten to describe what `q4.parquet` is
and where it came from — see "Every dataset has a README" below.

Scripts run more than once. To open a dataset that may already exist:

```python
ds = catalog.get_dataset("churn", create_if_missing=True)
catalog.datasets()                              # what exists
```

| Object | Use it for |
| --- | --- |
| `Catalog` | `create_dataset`, `get_dataset`, `datasets()`, `gc()` |
| `Dataset` | `commit()`, `history()`, `read_text()`, `local_files()`, `checkout()`, `refresh()` |
| `Commit` | `files`, `message`, `timestamp`, `tags`, `metadata`, `diff()` |
| `File` | `read_bytes()`, `open()`, `download_to()`, `.size`, `.hash` |
| `kirin.query` | metadata predicates for `ds.find_commits(metadata_filter=...)` |

`commit()` returns a `CommitResult`: `.skipped`, `.uploaded_blobs`,
`.deduplicated_blobs`. Pin a result with `ds.current_commit.hash`.

## The non-negotiable rules

1. **Never write a versioned file in place.** To "update" a file, `commit()`
   again with the same logical path. The old bytes stay in history.
2. **Logical paths, not disk paths.** `add_files` keys are POSIX paths
   *inside* the dataset (`"raw/train.parquet"`). A plain list of paths uses the
   basename and rejects duplicates; use a `dict` for nested paths.
3. **Pass paths or bytes, never objects or text.** Kirin does not serialize
   DataFrames or models — write them first (`df.to_parquet(tmp)`) and commit
   the file. A `str` in the dict form is always a **file path**; contents go
   in as `text.encode("utf-8")`. A multi-line `str` raises `TypeError`.
4. **`ConcurrentCommitError` means someone else committed first.** Nothing of
   yours was lost and nothing of theirs was overwritten. Call `ds.refresh()`,
   look at what landed (`ds.history(limit=3)`), then re-apply. A retry
   *without* `refresh()` fails again — the handle still expects the stale
   parent.
5. **A detached `Dataset` cannot commit.** `ds.checkout(old_hash)` pins you to
   a past version; call `ds.checkout()` to return to the tip. To *read* an old
   version without detaching, use `ds.get_commit(ref).read_text("README.md")`.
6. **History is linear.** No branches, no merges. Two variants → two datasets.

## Every dataset has a README — keep it true

`create_dataset()` seeds a `README.md` as the first commit. It is an ordinary
versioned file with no engine magic, and **you own it**. The loop for every
data task:

1. `ds.read_text("README.md")` **before** you touch the data — it is the only
   place the "why" lives.
2. Do the work. Write outputs to files; never pass objects.
3. Rewrite the README **wholesale** from the old text plus what you just did,
   and commit it **in the same commit** as the data. A data-changing commit
   that leaves the README stale is incomplete.
4. Before committing, ask: did this add/remove/rename a file, change how a
   file is produced, apply a filter, or reveal a gap? If yes, the README
   changes in this commit.

```python
ds.commit(
    "Drop null-label rows after vendor join",
    add_files={
        "raw/train.parquet": cleaned_path,
        "README.md": readme_text.encode("utf-8"),
    },
    remove_files=["raw/dirty.parquet"],
    metadata={"rows_before": 12000, "rows_after": 11640, "dropped_pct": 3.0},
    tags=["cleaning"],
)
```

If `README.md` is absent (older dataset, `seed_readme=False`, or one created
via a standalone `Dataset(root, name)`), write one in your first commit.

Write it for the next agent, not for you: upstream source, filters applied,
known gaps, which columns are derived. Do not invent a separate changelog file;
the commit history already is one.

## `metadata` versus README

Commit `metadata` is small, structured, and **queryable** (and hashed into the
commit, so it cannot be tampered with). The README is prose for humans. If a
future agent would want to **filter** on it, `metadata`; if it would need to
**read** it to understand the data, README.

```python
from kirin.query import metadata_gte, metadata_lt

ds.find_commits(tags=["cleaning"], metadata_filter=metadata_lt("dropped_pct", 5))
```

## Common tasks

```python
# What changed between two commits (full hash or any >=4-char prefix)
d = ds.compare_commits("a1b2c3d4", "e5f6a7b8")
d.added_files        # {"path": FileEntry}   FileEntry has .hash, .size, .content_type
d.modified_files     # {"path": (old_entry, new_entry)}; also .removed_files, .unchanged_files

# Size, hash, existence without downloading
f = ds.files["raw/train.parquet"]; f.size; f.hash
ds.has_file("raw/train.parquet"); ds.list_files()

# Materialize only some files, to a directory you choose
report = ds.materialize("./out", paths=["raw/train.parquet"])   # report.files: {logical: Path}

# local_files() is lazy: each paths[...] access fetches exactly one file
with ds.local_files() as paths:
    df = pl.read_parquet(paths["raw/train.parquet"])
```

## Reproducing a result later

Pin the commit hash when you produce a result, then check it out to recreate
the exact inputs:

```python
snapshot = ds.current_commit.hash          # record this next to the result
...
ds.checkout(snapshot)                      # same bytes, verified by hash
with ds.local_files() as paths:
    df = pl.read_parquet(paths["raw/train.parquet"])
ds.checkout()                              # back to tip before committing
```

## Storage and auth

Local disk needs nothing. Cloud buckets take a URI plus optional
`storage_options`; Kirin never needs the `aws` or `gcloud` CLI:

```python
from kirin.auth import r2_options, HttpCredentialProvider

Catalog("s3://bucket", storage_options=r2_options("{{ account_id }}"))
Catalog("gs://bucket", storage_options={"credential_provider": HttpCredentialProvider(
    "{{ vendor_url }}", provider="gcs", bearer_token="{{ token }}")})
```

Caching is on by default for remote buckets (off for `file://` and
`memory://`); pass `cache=False` to disable.

## Pitfalls

- `skip_if_no_changes=True` is safe in reactive notebooks: an identical
  snapshot returns `skipped=True` without adding history.
- A `Dataset` from a `Catalog` pins every commit to the head it last observed,
  so a racing writer surfaces as `ConcurrentCommitError`, never a lost update.
  Pass `expected_parent=<hash>` only when you derived a change from a commit
  you read via `get_commit()` and want to assert that exact parent.
- Dataset names match `[a-z0-9][a-z0-9._-]{0,127}` (start with a letter or
  digit, ≤128 chars, no trailing `.`, and not `nul`/`aux`/`com1`-style device
  names). Logical paths are NFC and case-sensitive on Linux but must not
  collide case-insensitively (`Data.csv` and `data.csv` in one commit is an
  error).
- `commit()` with nothing to add or remove raises `EmptyCommitError`;
  removing an absent path raises `CommitFileNotFoundError`.
- `gc()` defaults to `dry_run=True` and only reclaims blobs older than 24h;
  run it during a quiet window with no concurrent commits.
