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


def start_scripted(script, poll_interval=0.05):
    ScriptedHandler.script = script
    ScriptedHandler.hit_log = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), ScriptedHandler)
    t = threading.Thread(
        target=srv.serve_forever, kwargs={"poll_interval": poll_interval}, daemon=True
    )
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
    """A user-iterator error propagates raw; a socket failure becomes StorageError."""
    srv, url = start_scripted({"/v1/objects/chunked": (200, {"ETag": '"e"'}, b"")})
    try:
        proxy = HttpProxyBackend(url, allow_http=True)

        class Sentinel(Exception):
            pass

        def bad_iter():
            yield b"ok"
            raise Sentinel("user iterator failed")

        # The iterator's own exception must surface unchanged so callers can
        # distinguish 'my data source broke' from 'the proxy broke'.
        with pytest.raises(Sentinel):
            proxy.put_if_absent("chunked", bad_iter())
    finally:
        srv.shutdown()
        srv.server_close()
    # (The scripted mock always answers 200, so it cannot demonstrate that an
    # aborted upload is left unpublished; the real Wire Protocol v1 reference
    # server in test_http_proxy_backend.py covers that via verify_cas_support.)

    # A refused connection is a transport failure, not a data failure.
    probe = ThreadingHTTPServer(("127.0.0.1", 0), ScriptedHandler)
    dead_port = probe.server_address[1]
    probe.server_close()
    dead = HttpProxyBackend(
        f"http://127.0.0.1:{dead_port}", allow_http=True, timeout_seconds=2
    )
    with pytest.raises(StorageError):
        dead.put_if_absent("anykey", iter([b"x"]))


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
    """get_stream yields raw chunks; 0-byte object yields zero chunks; 404 surfaces."""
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
    """inherit_env=True merges os.environ with explicit env; explicit env wins."""
    monkeypatch.setenv("PARENT_VAR", "from-parent")
    script = (
        "import json, os; "
        "p = os.environ.get('PARENT_VAR',''); "
        "e = os.environ.get('EXPLICIT_VAR',''); "
        "o = os.environ.get('OVERRIDE_VAR',''); "
        "print(json.dumps({'token': p + '|' + e + '|' + o, 'expires_at': None}))"
    )
    monkeypatch.setenv("OVERRIDE_VAR", "from-parent")
    cmd = CommandCredentialProvider(
        [sys.executable, "-c", script],
        provider="gcs",
        env={"EXPLICIT_VAR": "explicit", "OVERRIDE_VAR": "explicit"},
        inherit_env=True,
    )
    cred = cmd()
    assert cred["token"] == "from-parent|explicit|explicit"

    # inherit_env=False passes ONLY the explicit env dict: PARENT_VAR (set in
    # os.environ) is absent, while both keys from env= are present.
    isolated = CommandCredentialProvider(
        [sys.executable, "-c", script],
        provider="gcs",
        env={"EXPLICIT_VAR": "explicit", "OVERRIDE_VAR": "explicit"},
        inherit_env=False,
    )
    assert isolated()["token"] == "|explicit|explicit"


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


# @spec AUTH-SEC-005, AUTH-SEC-006, AUTH-SEC-009
def test_presigned_redirect_follow_strips_headers_and_merges_metadata():
    """Allowed 307 is followed with zero proxy headers; ETag/version merge from the 307."""
    seen: dict = {}

    class DataTarget(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            seen["headers"] = {k.lower(): v for k, v in self.headers.items()}
            seen["range"] = self.headers.get("Range")
            body = b"presigned-body"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    data_srv = ThreadingHTTPServer(("127.0.0.1", 0), DataTarget)
    data_port = data_srv.server_address[1]
    threading.Thread(
        target=data_srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    ).start()
    location = f"http://127.0.0.1:{data_port}/signed?X-Amz-Signature=SECRET"

    srv, url = start_scripted(
        {
            "/v1/objects/blob": (
                307,
                {"Location": location, "ETag": '"from-307"', "X-Kirin-Version": "v9"},
                b"",
            )
        }
    )
    try:
        proxy = HttpProxyBackend(
            url,
            token_provider="PROXY_SECRET",
            headers={"X-Custom-Secret": "CUSTOM", "Cookie": "sid=1"},
            allow_http=True,
            allow_presigned_redirects=True,
            allowed_redirect_hosts=["127.0.0.1"],
        )
        resp = proxy.get_bytes("blob")
        assert resp.data == b"presigned-body"
        # Every proxy and caller header is stripped on the redirect hop.
        assert "authorization" not in seen["headers"]
        assert "x-custom-secret" not in seen["headers"]
        assert "cookie" not in seen["headers"]
        assert "x-kirin-protocol-version" not in seen["headers"]
        # Metadata missing from the data response is inherited from the 307.
        assert resp.info.version.e_tag == "from-307"
        assert resp.info.version.version == "v9"

        # A Range request is the ONLY header forwarded. The reader asks for
        # max(requested, buffer_size) bytes, so a 6-byte read with buffer_size=6
        # fetches exactly bytes 0-5.
        with proxy.open_reader(
            "blob", size=len(b"presigned-body"), buffer_size=6
        ) as fh:
            assert fh.read(6) == b"presig"
        assert seen["range"] == "bytes=0-5"
    finally:
        srv.shutdown()
        srv.server_close()
        data_srv.shutdown()
        data_srv.server_close()


# @spec AUTH-SEC-006
def test_presigned_redirect_rejects_second_hop_and_userinfo():
    """A redirect from the redirect target is refused; Location with userinfo is refused."""

    class SecondHop(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            self.send_response(307)
            self.send_header("Location", "http://127.0.0.1:1/again")
            self.send_header("Content-Length", "0")
            self.end_headers()

    hop_srv = ThreadingHTTPServer(("127.0.0.1", 0), SecondHop)
    hop_port = hop_srv.server_address[1]
    threading.Thread(
        target=hop_srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    ).start()

    srv, url = start_scripted(
        {
            "/v1/objects/hop": (
                307,
                {"Location": f"http://127.0.0.1:{hop_port}/x"},
                b"",
            ),
            "/v1/objects/userinfo": (
                307,
                {"Location": "http://ak:sk@127.0.0.1:1/x"},
                b"",
            ),
        }
    )
    try:
        proxy = HttpProxyBackend(
            url,
            allow_http=True,
            allow_presigned_redirects=True,
            allowed_redirect_hosts=["127.0.0.1"],
        )
        with pytest.raises(StorageError, match="maximum 1 hop"):
            proxy.get_bytes("hop")
        with pytest.raises(StorageError, match="userinfo"):
            proxy.get_bytes("userinfo")
    finally:
        srv.shutdown()
        srv.server_close()
        hop_srv.shutdown()
        hop_srv.server_close()


# @spec AUTH-SEC-009
def test_host_matches_allowlist_uses_dns_label_boundary():
    """Suffix matching is exact-host or label-boundary only; lookalike hosts fail."""
    from kirin.auth.http_proxy import host_matches_allowlist

    allow = ("amazonaws.com", "r2.cloudflarestorage.com")
    assert host_matches_allowlist("s3.amazonaws.com", allow)
    assert host_matches_allowlist("amazonaws.com", allow)
    assert host_matches_allowlist("acct.eu.r2.cloudflarestorage.com", allow)
    # Normalize case and a trailing dot before comparing.
    assert host_matches_allowlist("S3.AMAZONAWS.COM.", allow)
    # These must NEVER match: a bare endswith() regression would admit all three.
    assert not host_matches_allowlist("evilamazonaws.com", allow)
    assert not host_matches_allowlist("amazonaws.com.evil.example", allow)
    assert not host_matches_allowlist("notr2.cloudflarestorage.com", allow)


# @spec AUTH-SEC-006
def test_presigned_redirect_only_follows_302_and_307():
    """301/303/308 are refused even with redirects enabled; 302 is followed like 307."""

    class Target(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    tgt = ThreadingHTTPServer(("127.0.0.1", 0), Target)
    tgt_port = tgt.server_address[1]
    threading.Thread(
        target=tgt.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    ).start()
    loc = f"http://127.0.0.1:{tgt_port}/signed"

    srv, url = start_scripted(
        {
            "/v1/objects/r301": (301, {"Location": loc}, b""),
            "/v1/objects/r303": (303, {"Location": loc}, b""),
            "/v1/objects/r308": (308, {"Location": loc}, b""),
            "/v1/objects/r302": (302, {"Location": loc}, b""),
        }
    )
    try:
        proxy = HttpProxyBackend(
            url,
            allow_http=True,
            allow_presigned_redirects=True,
            allowed_redirect_hosts=["127.0.0.1"],
        )
        for key in ("r301", "r303", "r308"):
            with pytest.raises(StorageError):
                proxy.get_bytes(key)
        assert proxy.get_bytes("r302").data == b"ok"
    finally:
        srv.shutdown()
        srv.server_close()
        tgt.shutdown()
        tgt.server_close()


# @spec AUTH-PRXY-012
def test_get_stream_and_get_bytes_truncated_body_raise_storage_error():
    """A body shorter than Content-Length surfaces as StorageError, never partial data."""

    class Truncating(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "10")
            self.end_headers()
            self.wfile.write(b"abcd")  # lie: promise 10, send 4, then hang up
            self.close_connection = True

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Truncating)
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    threading.Thread(
        target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    ).start()
    try:
        proxy = HttpProxyBackend(url, allow_http=True)
        with pytest.raises(StorageError):
            with proxy.get_stream("trunc", chunk_size=2) as chunks:
                b"".join(chunks)
        with pytest.raises(StorageError):
            proxy.get_bytes("trunc")
    finally:
        srv.shutdown()
        srv.server_close()


# @spec AUTH-SEC-006
def test_redirect_strip_assertion_has_hop_one_positive_control():
    """The stripping test is only meaningful if hop 1 actually carried the headers."""
    # Re-run the scripted-307 scenario and inspect what the *proxy* received.
    srv, url = start_scripted({"/v1/objects/blob": (404, {}, b"")})
    try:
        proxy = HttpProxyBackend(
            url,
            token_provider="PROXY_SECRET",
            headers={"X-Custom-Secret": "CUSTOM", "Cookie": "sid=1"},
            allow_http=True,
            allow_presigned_redirects=True,
            allowed_redirect_hosts=["127.0.0.1"],
        )
        with pytest.raises(ObjectNotFoundError):
            proxy.get_bytes("blob")
    finally:
        srv.shutdown()
        srv.server_close()
    hop1 = ScriptedHandler.hit_log[0][2]
    assert hop1["Authorization"] == "Bearer PROXY_SECRET"
    assert hop1["X-Custom-Secret"] == "CUSTOM"
    assert hop1["Cookie"] == "sid=1"
    assert hop1["X-Kirin-Protocol-Version"] == "1"


# @spec AUTH-CRED-022, AUTH-CRED-023
def test_command_helper_is_killed_and_reaped_on_timeout_and_overflow(monkeypatch):
    """Both the timeout and the stdout-overflow paths reap the child (no zombies)."""
    import kirin.auth.command as cmd_mod

    spawned: list = []
    real_popen = cmd_mod.subprocess.Popen

    class RecordingPopen(real_popen):  # type: ignore[misc,valid-type]
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            spawned.append(self)

    monkeypatch.setattr(cmd_mod.subprocess, "Popen", RecordingPopen)

    slow = CommandCredentialProvider(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        provider="s3",
        timeout_seconds=0.5,
    )
    with pytest.raises(StorageAuthError, match="timed out"):
        slow()
    flood = CommandCredentialProvider(
        [sys.executable, "-c", "import sys; sys.stdout.write('x' * 200_000)"],
        provider="s3",
    )
    with pytest.raises(PayloadTooLargeError):
        flood()

    assert len(spawned) == 2
    for proc in spawned:
        assert proc.returncode is not None, "child not reaped"
        assert proc.returncode < 0, "child exited on its own instead of being signalled"


# @spec AUTH-PRXY-013
def test_open_reader_truncated_range_raises_storage_error():
    """A dropped connection mid-range surfaces as StorageError, never short data."""

    class ShortRange(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            rng = self.headers.get("Range", "")
            if rng:
                # Promise a 206 covering 8 bytes but send only 3, then hang up.
                self.send_response(206)
                self.send_header("Content-Range", "bytes 0-7/20")
                self.send_header("Content-Length", "8")
            else:
                self.send_response(200)
                self.send_header("Content-Length", "20")
            self.end_headers()
            self.wfile.write(b"abc")
            self.close_connection = True

    srv = ThreadingHTTPServer(("127.0.0.1", 0), ShortRange)
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    threading.Thread(
        target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    ).start()
    try:
        proxy = HttpProxyBackend(url, allow_http=True)
        with pytest.raises(StorageError):
            with proxy.open_reader("blob", size=20, buffer_size=8) as fh:
                fh.read()
    finally:
        srv.shutdown()
        srv.server_close()


# @spec AUTH-PRXY-013
def test_open_reader_seek_past_truncated_body_raises_storage_error():
    """A 200 that ignores Range and dies during the skip raises instead of returning b''."""

    class DiesDuringSkip(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            self.send_response(200)  # ignore Range entirely
            self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.write(b"0123456789")  # only 10 of 100 bytes
            self.close_connection = True

    srv = ThreadingHTTPServer(("127.0.0.1", 0), DiesDuringSkip)
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    threading.Thread(
        target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    ).start()
    try:
        proxy = HttpProxyBackend(url, allow_http=True)
        with pytest.raises(StorageError):
            with proxy.open_reader("blob", size=100, buffer_size=4) as fh:
                fh.seek(50)
                fh.read()
    finally:
        srv.shutdown()
        srv.server_close()
