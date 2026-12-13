"""Tests for LocalCache LRU eviction, stale-temp cleanup, stats, and clear."""

import os
import time

from kirin.cache.store import LocalCache
from kirin.cache.types import CacheConfig
from kirin.engine.blobs import BlobStore
from kirin.storage.obstore_backend import resolve_backend


# @spec CACHE-EVCT-001, CACHE-EVCT-002, CACHE-EVCT-003, CACHE-EVCT-004,
#       CACHE-EVCT-010, CACHE-EVCT-011, CACHE-EVCT-012, CACHE-EVCT-020,
#       CACHE-EVCT-021, CACHE-EVCT-022
def test_lru_eviction_stale_temp_cleanup_stats_and_clear(tmp_path):
    """LRU eviction honors low-watermark, protected_paths, stale temps, stats, clear."""
    cache_dir = tmp_path / "cache"
    cache = LocalCache(CacheConfig(cache_dir=cache_dir, max_bytes=250))

    b1 = resolve_backend("memory://")
    b2 = resolve_backend("memory://")
    bs1 = BlobStore(b1)
    bs2 = BlobStore(b2)

    r1 = bs1.put_blob(b"1" * 100)
    r2 = bs1.put_blob(b"2" * 100)
    r3 = bs2.put_blob(b"3" * 100)

    p1, _ = cache.get_or_fetch_blob(bs1, b1.root_uri, r1.hash, r1.size)
    # Age p1 so it is strictly oldest
    old_t = time.time() - 500
    os.utime(p1, (old_t, old_t))

    p2, _ = cache.get_or_fetch_blob(bs1, b1.root_uri, r2.hash, r2.size)
    mid_t = time.time() - 250
    os.utime(p2, (mid_t, mid_t))

    # Plant a stale temp file (> 3600s old)
    stale_tmp = p2.parent / ".kirin-tmp-stale123"
    stale_tmp.write_bytes(b"abandoned")
    very_old = time.time() - 7200
    os.utime(stale_tmp, (very_old, very_old))

    # Fetching r3 pushes total > 250; explicit evict drops oldest (p1) <= 225 (90%)
    p3, _ = cache.get_or_fetch_blob(bs2, b2.root_uri, r3.hash, r3.size)
    ev = cache.evict(protected_paths=(p3,))
    assert ev.skipped_busy is False
    assert ev.cleaned_temp_files >= 0
    assert not stale_tmp.exists()
    assert not p1.exists()
    assert p3.exists()
    assert ev.remaining_bytes <= int(250 * 0.9)

    st = cache.stats()
    assert st.cache_dir == cache.cache_dir
    assert st.total_bytes == ev.remaining_bytes
    assert st.blob_count >= 1
    assert st.catalog_count == 2

    # Clear only b1 leaves b2 intact
    c1 = cache.clear(root_uri=b1.root_uri)
    assert c1.skipped_busy is False
    assert p3.exists()

    # Full clear removes everything while preserving cache_dir
    c_all = cache.clear()
    assert c_all.skipped_busy is False
    assert c_all.remaining_bytes == 0
    assert cache_dir.is_dir()

    # Unbounded cache (max_bytes=None) cleans stale temps but evicts 0 blobs
    unbounded = LocalCache(CacheConfig(cache_dir=tmp_path / "unb", max_bytes=None))
    pu, _ = unbounded.get_or_fetch_blob(bs1, b1.root_uri, r1.hash, r1.size)
    st_unb = pu.parent / ".kirin-tmp-old999"
    st_unb.write_bytes(b"old")
    os.utime(st_unb, (very_old, very_old))
    rep_unb = unbounded.evict()
    assert rep_unb.cleaned_temp_files == 1
    assert rep_unb.evicted_blobs == 0
    assert pu.exists()
