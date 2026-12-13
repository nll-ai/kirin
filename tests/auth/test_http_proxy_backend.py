"""Tests for HttpProxyBackend over a live Wire Protocol v1 reference server."""

import json
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from kirin import (
    Catalog,
    ConcurrentCommitError,
    ObjectAlreadyExistsError,
    ObjectNotFoundError,
    PayloadTooLargeError,
    PreconditionFailedError,
    StorageAuthError,
    StorageBackend,
    StorageConfigError,
    StorageError,
    verify_cas_support,
)
from kirin.auth import HttpProxyBackend
from kirin.storage.obstore_backend import resolve_backend
from kirin.storage.types import ObjectVersion


def start_reference_proxy(
    *,
    required_token: str = "PROXY_SECRET_TOKEN",
    redirect_data_url: str | None = None,
    force_200_for_range: bool = False,
):
    """Launch a real local ThreadingHTTPServer implementing Kirin Wire Protocol v1."""
    backing = resolve_backend("memory://")
    seen_requests: list[dict] = []

    class ProxyHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args) -> None:
            return

        def check_auth(self) -> bool:
            if self.headers.get("Authorization") != f"Bearer {required_token}":
                self.send_response(401)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return False
            return True

        def extract_key(self, path: str) -> str:
            rel = path[len("/v1/objects/") :]
            return "/".join(unquote(seg) for seg in rel.split("/"))

        def send_json(self, status: int, obj: dict) -> None:
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def read_body(self) -> tuple[bytes | None, bool]:
            te = (self.headers.get("Transfer-Encoding") or "").lower()
            if "chunked" in te:
                buf = bytearray()
                while True:
                    line = self.rfile.readline()
                    if not line:
                        return None, False  # aborted before terminal 0 chunk!
                    size = int(line.strip().split(b";", 1)[0], 16)
                    if size == 0:
                        self.rfile.readline()
                        return bytes(buf), True
                    chunk = self.rfile.read(size)
                    if len(chunk) < size:
                        return None, False
                    self.rfile.read(2)  # CRLF
                    buf.extend(chunk)
            length = int(self.headers.get("Content-Length", "0"))
            data = self.rfile.read(length) if length else b""
            if len(data) < length:
                return None, False
            return data, True

        def do_HEAD(self) -> None:
            if not self.check_auth():
                return
            key = self.extract_key(urlsplit(self.path).path)
            try:
                info = backing.head(key)
            except ObjectNotFoundError:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(info.size))
            self.send_header("Last-Modified", info.last_modified.isoformat())
            if info.version.e_tag:
                self.send_header("ETag", info.version.e_tag)
            self.end_headers()

        def do_GET(self) -> None:
            if not self.check_auth():
                return
            parts = urlsplit(self.path)
            if parts.path == "/v1/list":
                qs = parse_qs(parts.query)
                prefix = qs.get("prefix", [""])[0]
                objs = [
                    {
                        "path": m.path,
                        "size": m.size,
                        "last_modified": m.last_modified.isoformat(),
                        "e_tag": m.version.e_tag,
                        "version": m.version.version,
                    }
                    for m in backing.list_prefix(prefix)
                ]
                self.send_json(200, {"objects": objs, "next_cursor": None})
                return
            if parts.path == "/v1/list-delimiter":
                qs = parse_qs(parts.query)
                prefix = qs.get("prefix", [""])[0]
                res = backing.list_with_delimiter(prefix)
                objs = [
                    {
                        "path": m.path,
                        "size": m.size,
                        "last_modified": m.last_modified.isoformat(),
                        "e_tag": m.version.e_tag,
                        "version": m.version.version,
                    }
                    for m in res.objects
                ]
                self.send_json(
                    200,
                    {
                        "common_prefixes": [p + "/" for p in res.common_prefixes],
                        "objects": objs,
                        "next_cursor": None,
                    },
                )
                return

            key = self.extract_key(parts.path)
            if redirect_data_url is not None and key.startswith("blobs/"):
                self.send_response(307)
                self.send_header("Location", redirect_data_url)
                self.send_header("ETag", '"redir-etag"')
                self.send_header(
                    "Last-Modified", datetime.now(timezone.utc).isoformat()
                )
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            try:
                resp = backing.get_bytes(key)
            except ObjectNotFoundError:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            range_hdr = self.headers.get("Range")
            if range_hdr and range_hdr.startswith("bytes="):
                start_s, end_s = range_hdr[6:].split("-", 1)
                start = int(start_s)
                end = int(end_s)
                if start >= len(resp.data) or end >= len(resp.data):
                    self.send_response(416)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if force_200_for_range:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(resp.data)))
                    self.end_headers()
                    self.wfile.write(resp.data)
                    return
                slice_bytes = resp.data[start : end + 1]
                self.send_response(206)
                self.send_header(
                    "Content-Range", f"bytes {start}-{end}/{len(resp.data)}"
                )
                self.send_header("Content-Length", str(len(slice_bytes)))
                self.end_headers()
                self.wfile.write(slice_bytes)
                return

            self.send_response(200)
            self.send_header("Content-Length", str(len(resp.data)))
            self.send_header("Last-Modified", resp.info.last_modified.isoformat())
            if resp.info.version.e_tag:
                self.send_header("ETag", resp.info.version.e_tag)
            self.end_headers()
            self.wfile.write(resp.data)

        def do_PUT(self) -> None:
            if not self.check_auth():
                return
            key = self.extract_key(urlsplit(self.path).path)
            data, complete = self.read_body()
            if not complete or data is None:
                return  # Mid-stream abort -> do NOT publish!

            if_none_match = self.headers.get("If-None-Match")
            if_match = self.headers.get("If-Match")
            try:
                if if_none_match == "*":
                    ver = backing.put_if_absent(key, data)
                elif if_match is not None:
                    ver = backing.put_if_match(
                        key, data, ObjectVersion(e_tag=if_match, version=None)
                    )
                else:
                    self.send_response(501)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
            except ObjectAlreadyExistsError:
                self.send_response(412)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            except PreconditionFailedError:
                self.send_response(412)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            self.send_response(201)
            if ver.e_tag:
                self.send_header("ETag", ver.e_tag)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_DELETE(self) -> None:
            if not self.check_auth():
                return
            key = self.extract_key(urlsplit(self.path).path)
            try:
                backing.delete(key, missing_ok=False)
            except ObjectNotFoundError:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self) -> None:
            if not self.check_auth():
                return
            parts = urlsplit(self.path)
            if parts.path == "/v1/delete-many":
                raw, _ = self.read_body()
                payload = json.loads(raw or b"{}")
                deleted = []
                missing = []
                for k in payload.get("keys", []):
                    try:
                        backing.delete(k, missing_ok=False)
                        deleted.append(k)
                    except ObjectNotFoundError:
                        missing.append(k)
                self.send_json(200, {"deleted": deleted, "missing": missing})
                return
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), ProxyHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_address[1]}", seen_requests


# @spec AUTH-PRXY-001, AUTH-PRXY-002, AUTH-PRXY-003, AUTH-PRXY-004,
#       AUTH-PRXY-010, AUTH-PRXY-011, AUTH-PRXY-012, AUTH-PRXY-013,
#       AUTH-PRXY-014, AUTH-PRXY-015, AUTH-PRXY-016, AUTH-PRXY-020,
#       AUTH-PRXY-021, AUTH-PRXY-022, AUTH-PRXY-023, AUTH-SEC-001,
#       AUTH-SEC-002, AUTH-SEC-011
def test_http_proxy_backend_full_catalog_cas_streaming_and_gc(tmp_path):
    """HttpProxyBackend passes verify_cas_support and runs full Catalog/Dataset/GC end-to-end."""
    server, base_url, _ = start_reference_proxy()
    try:
        # Cleartext rejected without allow_http=True
        with pytest.raises(StorageConfigError):
            HttpProxyBackend(base_url, token_provider="PROXY_SECRET_TOKEN")

        proxy = HttpProxyBackend(
            base_url,
            token_provider=lambda: "PROXY_SECRET_TOKEN",
            allow_http=True,
        )
        assert isinstance(proxy, StorageBackend)
        assert "PROXY_SECRET_TOKEN" not in repr(proxy)

        # Bad token -> StorageAuthError
        bad_proxy = HttpProxyBackend(
            base_url, token_provider="WRONG_TOKEN", allow_http=True
        )
        with pytest.raises(StorageAuthError):
            bad_proxy.list_with_delimiter("")

        # Passes full CAS + mid-stream abort diagnostic!
        verify_cas_support(proxy)

        # Full Catalog / Dataset / Commit / LocalFileView / GC flow over HTTP proxy!
        catalog = Catalog(proxy, cache=False)
        ds = catalog.create_dataset("remote_ds", description="Over HTTPS proxy")
        r1 = ds.commit(
            "First commit over proxy",
            add_files={"raw/data.csv": b"a,b\n1,2\n", "empty.bin": b""},
            tags=["v1"],
        )
        assert catalog.datasets() == ["remote_ds"]

        # 0-byte open_reader performs zero Range requests and returns b"" cleanly
        empty_f = ds.get_file("empty.bin")
        assert empty_f is not None
        with empty_f.open("rb", verify=False) as fh:
            assert fh.read() == b""

        # Non-empty open_reader (Range 206) and size overshoot (416 -> StorageError)
        data_f = ds.get_file("raw/data.csv")
        assert data_f is not None
        with data_f.open("rb", verify=False, buffer_size=4) as fh:
            assert fh.read(4) == b"a,b\n"
            assert fh.read() == b"1,2\n"
        with pytest.raises(StorageError):
            with proxy.open_reader(
                f"blobs/{data_f.hash[:2]}/{data_f.hash[2:]}", size=999
            ) as fh:
                fh.read()

        # max_bytes enforced on get_bytes
        with pytest.raises(PayloadTooLargeError):
            proxy.get_bytes(f"blobs/{data_f.hash[:2]}/{data_f.hash[2:]}", max_bytes=2)

        # Concurrent CAS conflict detected over proxy
        stale = catalog.get_dataset("remote_ds")
        ds.commit("Second commit", add_files={"raw/data.csv": b"a,b\n3,4\n"})
        with pytest.raises(ConcurrentCommitError):
            stale.commit("Stale", add_files={"x.txt": b"x"})

        # Outbound ETag with forbidden quotes/CRLF rejected with ValueError
        with pytest.raises(ValueError):
            proxy.put_if_match(
                "datasets/remote_ds/head.json",
                b"{}",
                ObjectVersion(e_tag='bad"quote', version=None),
            )

        # delete_many missing_ok=False raises ObjectNotFoundError
        with pytest.raises(ObjectNotFoundError):
            proxy.delete_many(["blobs/ff/absent"], missing_ok=False)

        # GC over proxy works end-to-end
        rep = catalog.gc(older_than=timedelta(0), dry_run=True)
        assert rep.scanned_datasets == 1
        assert rep.orphan_blobs == ()
        assert r1.manifest.hash
    finally:
        server.shutdown()
        server.server_close()


# @spec AUTH-SEC-005, AUTH-SEC-006, AUTH-SEC-007, AUTH-SEC-008, AUTH-SEC-009,
#       AUTH-PRXY-013
def test_presigned_redirect_strips_all_proxy_headers_and_checks_host():
    """Presigned 307 redirect strips Authorization/Cookie/custom headers and checks hosts."""
    received_headers: dict[str, str] = {}

    class DataTargetHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args) -> None:
            return

        def do_GET(self) -> None:
            received_headers.clear()
            for k, v in self.headers.items():
                received_headers[k.lower()] = v
            body = b"presigned-blob-payload"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    data_srv = ThreadingHTTPServer(("127.0.0.1", 0), DataTargetHandler)
    data_port = data_srv.server_address[1]
    data_thread = threading.Thread(target=data_srv.serve_forever, daemon=True)
    data_thread.start()

    proxy_srv, proxy_url, _ = start_reference_proxy(
        redirect_data_url=f"http://127.0.0.1:{data_port}/signed?X-Amz-Signature=SIG"
    )
    try:
        # Bare str / empty allowed_redirect_hosts rejected
        with pytest.raises(TypeError):
            HttpProxyBackend(
                proxy_url,
                allow_http=True,
                allow_presigned_redirects=True,
                allowed_redirect_hosts="127.0.0.1",  # type: ignore[arg-type]
            )
        with pytest.raises(StorageConfigError):
            HttpProxyBackend(
                proxy_url,
                allow_http=True,
                allow_presigned_redirects=True,
                allowed_redirect_hosts=["."],
            )

        # Default allow_presigned_redirects=False rejects 307 with StorageError
        no_redir = HttpProxyBackend(
            proxy_url, token_provider="PROXY_SECRET_TOKEN", allow_http=True
        )
        with pytest.raises(StorageError):
            no_redir.get_bytes("blobs/aa/bb")

        # allow_presigned_redirects=True without allowed_redirect_hosts -> StorageConfigError
        with pytest.raises(StorageConfigError):
            HttpProxyBackend(
                proxy_url,
                token_provider="PROXY_SECRET_TOKEN",
                allow_http=True,
                allow_presigned_redirects=True,
                allowed_redirect_hosts=None,
            )

        # Disallowed redirect host -> StorageError
        wrong_host = HttpProxyBackend(
            proxy_url,
            token_provider="PROXY_SECRET_TOKEN",
            allow_http=True,
            allow_presigned_redirects=True,
            allowed_redirect_hosts=["amazonaws.com"],
        )
        with pytest.raises(StorageError):
            wrong_host.get_bytes("blobs/aa/bb")

        # Allowed redirect host succeeds AND strips Authorization + custom headers + Cookie!
        ok_redir = HttpProxyBackend(
            proxy_url,
            token_provider="PROXY_SECRET_TOKEN",
            headers={"X-Custom-Secret": "SECRET", "Cookie": "sid=123"},
            allow_http=True,
            allow_presigned_redirects=True,
            allowed_redirect_hosts=["127.0.0.1"],
        )
        resp = ok_redir.get_bytes("blobs/aa/bb")
        assert resp.data == b"presigned-blob-payload"
        assert "authorization" not in received_headers
        assert "x-custom-secret" not in received_headers
        assert "cookie" not in received_headers
        assert "x-kirin-protocol-version" not in received_headers
    finally:
        proxy_srv.shutdown()
        proxy_srv.server_close()
        data_srv.shutdown()
        data_srv.server_close()


# @spec AUTH-PRXY-013, AUTH-PRXY-022
def test_proxy_200_range_fallback_and_pagination_cycle_detection():
    """ProxyStreamReader handles 200 OK Range fallback cleanly; cursor cycles raise StorageError."""
    srv, url, _ = start_reference_proxy(force_200_for_range=True)
    try:
        proxy = HttpProxyBackend(
            url, token_provider="PROXY_SECRET_TOKEN", allow_http=True
        )
        proxy.put_if_absent("blobs/aa/cc", b"0123456789abcdef")
        with proxy.open_reader("blobs/aa/cc", buffer_size=4) as fh:
            fh.seek(6)
            assert fh.read(4) == b"6789"
    finally:
        srv.shutdown()
        srv.server_close()

    # Cursor cycle server (A -> B -> A)
    cursors = iter(["cur-A", "cur-B", "cur-A"])

    class CycleHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args) -> None:
            return

        def do_GET(self) -> None:
            raw = json.dumps({"objects": [], "next_cursor": next(cursors)}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    cyc_srv = ThreadingHTTPServer(("127.0.0.1", 0), CycleHandler)
    cyc_t = threading.Thread(target=cyc_srv.serve_forever, daemon=True)
    cyc_t.start()
    try:
        cyc_proxy = HttpProxyBackend(
            f"http://127.0.0.1:{cyc_srv.server_address[1]}", allow_http=True
        )
        with pytest.raises(StorageError, match="cycle"):
            list(cyc_proxy.list_prefix(""))
    finally:
        cyc_srv.shutdown()
        cyc_srv.server_close()
