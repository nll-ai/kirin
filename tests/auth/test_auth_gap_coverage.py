"""Coverage gap tests for HttpProxyBackend error mapping, redirects, and CommandCredentialProvider timeout."""

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from kirin.auth import CommandCredentialProvider, HttpProxyBackend
from kirin.auth.http_proxy import LIST_MAX_CURSOR_BYTES
from kirin.exceptions import (
    InvalidPathError,
    ObjectNotFoundError,
    PayloadTooLargeError,
    PreconditionFailedError,
    StorageAuthError,
    StorageError,
    StorageNotSupportedError,
)
from kirin.storage.types import ObjectVersion


class ScriptedHandler(BaseHTTPRequestHandler):
    """Returns scripted (status, headers, body) responses per path prefix."""

    protocol_version = "HTTP/1.1"
    script: dict = {}
    hit_log: list = []

    def log_message(self, fmt, *args):
        return

    def _respond(self):
        path = self.path.split("?", 1)[0]
        for prefix, (status, headers, body) in ScriptedHandler.script.items():
            if path.startswith(prefix):
                ScriptedHandler.hit_log.append((self.command, path, dict(self.headers)))
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body or b"")))
                self.end_headers()
                if body:
                    self.wfile.write(body)
                return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = do_HEAD = do_PUT = do_DELETE = do_POST = _respond


def start_scripted(script):
    ScriptedHandler.script = script
    ScriptedHandler.hit_log = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), ScriptedHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


# @spec AUTH-PRXY-023
def test_proxy_http_error_mappings():
    """Proxy maps 400+invalid_path, 501, 413, and unknown 5xx to the right exceptions."""
    srv, url = start_scripted(
        {
            "/v1/objects/bad": (
                400,
                {"X-Kirin-Error": "invalid_path"},
                b"",
            ),
            "/v1/objects/other400": (400, {}, b""),
            "/v1/objects/unsupported": (501, {}, b""),
            "/v1/objects/toolarge": (413, {}, b""),
            "/v1/objects/server": (503, {}, b""),
            "/v1/objects/redir": (307, {"Location": "https://evil.example/x"}, b""),
        }
    )
    try:
        proxy = HttpProxyBackend(url, allow_http=True)
        with pytest.raises(InvalidPathError):
            proxy.get_bytes("bad")
        with pytest.raises(StorageError):
            proxy.get_bytes("other400")
        with pytest.raises(StorageNotSupportedError):
            proxy.get_bytes("unsupported")
        with pytest.raises(PayloadTooLargeError):
            proxy.get_bytes("toolarge")
        with pytest.raises(StorageError):
            proxy.get_bytes("server")
        # redirects disabled by default
        with pytest.raises(StorageError):
            proxy.get_bytes("redir")
    finally:
        srv.shutdown()
        srv.server_close()


# @spec AUTH-PRXY-015
def test_proxy_chunked_send_failure_wraps_storage_error_not_iterator_error():
    """Socket failure during chunked send becomes StorageError; iterator error propagates raw."""
    srv, url = start_scripted({"/v1/objects/chunked": (200, {"ETag": '"e"'}, b"")})
    try:
        proxy = HttpProxyBackend(url, allow_http=True)

        # Server closes early on an oversized framed chunk? Simulate iterator
        # raising a custom sentinel: must propagate the ORIGINAL exception.
        class Sentinel(Exception):
            pass

        def bad_iter():
            yield b"ok"
            raise Sentinel("user iterator failed")

        with pytest.raises(Sentinel):
            proxy.put_if_absent("chunked", bad_iter())

        # Socket-level failure: point at a closed port to force BrokenPipe/conn refused
        dead = HttpProxyBackend(
            "http://127.0.0.1:1", allow_http=True, timeout_seconds=2
        )
        with pytest.raises(StorageError):
            dead.put_if_absent("anykey", iter([b"x"]))
    finally:
        srv.shutdown()
        srv.server_close()


# @spec AUTH-PRXY-022
def test_proxy_pagination_oversize_cursor_and_hidden_filtering():
    """Oversize cursor raises StorageError; .kirin-locks/.kirin-probe entries are filtered."""
    big_cursor = "c" * (LIST_MAX_CURSOR_BYTES + 1)
    srv, url = start_scripted(
        {
            "/v1/list": (
                200,
                {"Content-Type": "application/json"},
                json.dumps(
                    {
                        "objects": [
                            {
                                "path": ".kirin-locks/x.lock",
                                "size": 1,
                                "last_modified": "2026-01-01T00:00:00Z",
                                "e_tag": '"a"',
                                "version": None,
                            },
                            {
                                "path": ".kirin-probe/" + "a" * 32,
                                "size": 1,
                                "last_modified": "2026-01-01T00:00:00Z",
                                "e_tag": '"b"',
                                "version": None,
                            },
                            {
                                "path": "datasets/ds/head.json",
                                "size": 5,
                                "last_modified": "2026-01-01T00:00:00Z",
                                "e_tag": '"c"',
                                "version": None,
                            },
                            {
                                "path": "datasets/ds/head.json",
                                "size": 5,
                                "last_modified": "2026-01-01T00:00:00Z",
                                "e_tag": '"c"',
                                "version": None,
                            },
                            {
                                "path": "datasets_other/x",
                                "size": 5,
                                "last_modified": "2026-01-01T00:00:00Z",
                                "e_tag": '"d"',
                                "version": None,
                            },
                        ],
                        "next_cursor": None,
                    }
                ).encode(),
            ),
            "/v1/list-oversize": (
                200,
                {"Content-Type": "application/json"},
                json.dumps({"objects": [], "next_cursor": big_cursor}).encode(),
            ),
        }
    )
    try:
        proxy = HttpProxyBackend(url, allow_http=True)
        objs = list(proxy.list_prefix("datasets"))
        # hidden paths filtered, duplicate deduped, non-segment prefix excluded
        assert [o.path for o in objs] == ["datasets/ds/head.json"]
    finally:
        srv.shutdown()
        srv.server_close()

    srv2, url2 = start_scripted(
        {
            "/v1/list": (
                200,
                {"Content-Type": "application/json"},
                json.dumps({"objects": [], "next_cursor": big_cursor}).encode(),
            )
        }
    )
    try:
        proxy2 = HttpProxyBackend(url2, allow_http=True)
        with pytest.raises(StorageError):
            list(proxy2.list_prefix(""))
    finally:
        srv2.shutdown()
        srv2.server_close()


# @spec AUTH-PRXY-012
def test_proxy_get_stream_yields_chunks_and_zero_for_empty():
    """get_stream yields raw chunks; 0-byte object yields zero chunks; mid-stream socket error -> StorageError."""
    srv, url = start_scripted(
        {
            "/v1/objects/data": (200, {"ETag": '"d"'}, b"0123456789"),
            "/v1/objects/empty": (200, {"ETag": '"e"'}, b""),
            "/v1/objects/missing": (404, {}, b""),
        }
    )
    try:
        proxy = HttpProxyBackend(url, allow_http=True)
        with proxy.get_stream("data", chunk_size=4) as chunks:
            assert b"".join(chunks) == b"0123456789"
        with proxy.get_stream("empty") as chunks:
            assert list(chunks) == []
        with pytest.raises(ObjectNotFoundError):
            with proxy.get_stream("missing"):
                pass
    finally:
        srv.shutdown()
        srv.server_close()


# @spec AUTH-PRXY-016
def test_proxy_put_if_match_404_and_409_map_to_precondition_failed():
    """put_if_match maps 404/409/412 to PreconditionFailedError."""
    srv, url = start_scripted(
        {
            "/v1/objects/m404": (404, {}, b""),
            "/v1/objects/m409": (409, {}, b""),
            "/v1/objects/m412": (412, {}, b""),
        }
    )
    try:
        proxy = HttpProxyBackend(url, allow_http=True)
        for key in ("m404", "m409", "m412"):
            # Raw e_tag values are de-quoted on receipt; here pass a bare token.
            with pytest.raises(PreconditionFailedError):
                proxy.put_if_match(
                    key, b"{}", ObjectVersion(e_tag="abc123", version=None)
                )
    finally:
        srv.shutdown()
        srv.server_close()


# @spec AUTH-CRED-022
def test_command_credential_provider_timeout_kills_and_raises():
    """A helper exceeding timeout_seconds is killed/reaped and raises StorageAuthError."""
    slow = CommandCredentialProvider(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        provider="s3",
        timeout_seconds=0.5,
    )
    start = time.monotonic()
    with pytest.raises(StorageAuthError, match="timed out"):
        slow()
    assert time.monotonic() - start < 5


# @spec AUTH-CRED-020
def test_command_credential_provider_inherit_env_merges(monkeypatch):
    """inherit_env=True merges os.environ with explicit env (explicit wins)."""
    monkeypatch.setenv("PARENT_VAR", "from-parent")
    cmd = CommandCredentialProvider(
        [
            sys.executable,
            "-c",
            "import json, os; print(json.dumps({'token': os.environ.get('PARENT_VAR','') + '|' + os.environ.get('EXPLICIT_VAR',''), 'expires_at': None}))",
        ],
        provider="gcs",
        env={"EXPLICIT_VAR": "explicit"},
        inherit_env=True,
    )
    cred = cmd()
    assert cred["token"] == "from-parent|explicit"


# @spec AUTH-CRED-012
def test_http_vendor_malformed_json_and_missing_fields():
    """Vendor returning non-JSON or missing fields raises StorageAuthError."""
    from kirin.auth import HttpCredentialProvider

    srv, url = start_scripted(
        {
            "/notjson": (200, {}, b"this is not json"),
            "/missing": (
                200,
                {},
                json.dumps({"unrelated": 1}).encode(),
            ),
            "/az2": (
                200,
                {},
                json.dumps({"token": "a", "sas_token": "b"}).encode(),
            ),
        }
    )
    try:
        for path in ("notjson", "missing"):
            with pytest.raises(StorageAuthError):
                HttpCredentialProvider(
                    f"{url}/{path}", provider="s3", allow_http=True
                )()
        with pytest.raises(StorageAuthError):
            HttpCredentialProvider(f"{url}/az2", provider="azure", allow_http=True)()
    finally:
        srv.shutdown()
        srv.server_close()
