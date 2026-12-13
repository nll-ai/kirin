"""Tests for HttpCredentialProvider, CommandCredentialProvider, presets, and cloud SDK bridges."""

import json
import ssl
import sys
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from kirin import (
    Catalog,
    PayloadTooLargeError,
    StorageAuthError,
    StorageConfigError,
)
from kirin.auth import (
    CommandCredentialProvider,
    HttpCredentialProvider,
    aws_boto3_provider,
    azure_identity_provider,
    b2_options,
    google_auth_provider,
    minio_options,
    r2_options,
    s3_compatible_options,
)
from kirin.auth.types import parse_credential_expiry, validate_ssl_context


# @spec AUTH-CRED-001, AUTH-CRED-002, AUTH-CRED-003, AUTH-SEC-003
def test_credential_expiry_and_ssl_context_validation():
    """parse_credential_expiry handles Z and offsets, rejects naive/past; ssl checks CERT_REQUIRED."""
    assert parse_credential_expiry(None) is None
    future_z = (
        (datetime.now(timezone.utc) + timedelta(hours=1))
        .isoformat()
        .replace("+00:00", "Z")
    )
    future_off = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    assert parse_credential_expiry(future_z).tzinfo == timezone.utc
    assert parse_credential_expiry(future_off).tzinfo == timezone.utc

    past = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()
    for bad in (123, "2026-12-12T00:00:00", past, "not-iso"):
        with pytest.raises(StorageAuthError):
            parse_credential_expiry(bad)

    ctx_ok = validate_ssl_context(None)
    assert ctx_ok.verify_mode == ssl.CERT_REQUIRED
    assert ctx_ok.check_hostname is True

    bad_ctx = ssl.create_default_context()
    bad_ctx.check_hostname = False
    bad_ctx.verify_mode = ssl.CERT_NONE
    with pytest.raises(StorageConfigError):
        validate_ssl_context(bad_ctx)


# @spec AUTH-CRED-004, AUTH-CRED-005, AUTH-CRED-010, AUTH-CRED-011,
#       AUTH-CRED-012, AUTH-CRED-013, AUTH-CRED-014, AUTH-SEC-001,
#       AUTH-SEC-002, AUTH-SEC-004, AUTH-SEC-011
def test_http_credential_provider_vending_caching_and_security():
    """HttpCredentialProvider vends, caches single-flight, blocks redirects/oversize, scrubs repr."""
    calls = {"n": 0, "auth": None, "body": None}
    exp = (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat()

    class VendorHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length) if length else b""
            calls["n"] += 1
            calls["auth"] = self.headers.get("Authorization")
            calls["body"] = raw_body
            if self.path == "/s3":
                payload = json.dumps(
                    {
                        "AccessKeyId": "AKIATEST1234567890",
                        "SecretAccessKey": "super-secret-value",
                        "SessionToken": "tok-abc",
                        "Expiration": exp,
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            elif self.path == "/redirect":
                self.send_response(307)
                self.send_header("Location", "https://evil.example/steal")
                self.end_headers()
            elif self.path == "/huge":
                payload = b"x" * 70_000
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            elif self.path == "/unauth":
                self.send_response(401)
                self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), VendorHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # Cleartext HTTP rejected unless allow_http=True
        with pytest.raises(StorageConfigError):
            HttpCredentialProvider(f"http://127.0.0.1:{port}/s3", provider="s3")

        # GET with body rejected; query in URL rejected; CRLF header rejected
        with pytest.raises(StorageConfigError):
            HttpCredentialProvider(
                f"http://127.0.0.1:{port}/s3",
                provider="s3",
                method="GET",
                body={"k": "v"},
                allow_http=True,
            )
        with pytest.raises(StorageConfigError):
            HttpCredentialProvider(
                f"https://127.0.0.1:{port}/s3?token=leak", provider="s3"
            )
        with pytest.raises(ValueError):
            HttpCredentialProvider(
                f"http://127.0.0.1:{port}/s3",
                provider="s3",
                bearer_token="bad\r\ntoken",
                allow_http=True,
            )
        # Bidi format char in header value and invalid header name rejected
        with pytest.raises(ValueError):
            HttpCredentialProvider(
                f"http://127.0.0.1:{port}/s3",
                provider="s3",
                headers={"X-Ok": "evil\u202evalue"},
                allow_http=True,
            )
        with pytest.raises(ValueError):
            HttpCredentialProvider(
                f"http://127.0.0.1:{port}/s3",
                provider="s3",
                headers={"Bad Header Name": "v"},
                allow_http=True,
            )

        provider = HttpCredentialProvider(
            f"http://127.0.0.1:{port}/s3",
            provider="s3",
            bearer_token="APP_SECRET_TOKEN",
            body={"dataset": "sales"},
            allow_http=True,
        )
        assert "APP_SECRET_TOKEN" not in repr(provider)

        cred1 = provider()
        cred2 = provider()  # served from SingleFlightCredentialCache!
        assert calls["n"] == 1
        assert calls["auth"] == "Bearer APP_SECRET_TOKEN"
        assert json.loads(calls["body"]) == {"dataset": "sales"}
        assert cred1["access_key_id"] == "AKIATEST1234567890"
        assert cred1["secret_access_key"] == "super-secret-value"
        assert cred1["token"] == "tok-abc"
        assert cred1 == cred2

        # Invalidate forces fresh fetch
        provider.invalidate()
        provider()
        assert calls["n"] == 2

        # Redirect -> StorageAuthError
        redir = HttpCredentialProvider(
            f"http://127.0.0.1:{port}/redirect", provider="s3", allow_http=True
        )
        with pytest.raises(StorageAuthError):
            redir()

        # Oversize response -> PayloadTooLargeError
        huge = HttpCredentialProvider(
            f"http://127.0.0.1:{port}/huge", provider="s3", allow_http=True
        )
        with pytest.raises(PayloadTooLargeError):
            huge()

        # 401 -> StorageAuthError
        unauth = HttpCredentialProvider(
            f"http://127.0.0.1:{port}/unauth", provider="s3", allow_http=True
        )
        with pytest.raises(StorageAuthError):
            unauth()
    finally:
        server.shutdown()
        server.server_close()


# @spec AUTH-CRED-020, AUTH-CRED-021, AUTH-CRED-022, AUTH-CRED-023,
#       AUTH-CRED-024, AUTH-SEC-010, AUTH-SEC-011, AUTH-SEC-014
def test_command_credential_provider_bounded_and_secret_safe():
    """CommandCredentialProvider runs shell=False, bounds stdout, never leaks stderr."""
    with pytest.raises(TypeError):
        CommandCredentialProvider("echo hi", provider="s3")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        CommandCredentialProvider([], provider="s3")
    with pytest.raises(ValueError):
        CommandCredentialProvider([sys.executable, "a\x00b"], provider="s3")
    with pytest.raises(StorageConfigError):
        CommandCredentialProvider(["/nonexistent/kirin-helper-xyz"], provider="s3")

    exp = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
    ok_script = (
        "import json, os; "
        "print(json.dumps({"
        "'Version': 1, "
        "'AccessKeyId': 'AKIAHELPER12345678', "
        "'SecretAccessKey': os.environ.get('HELPER_SECRET', 'none'), "
        f"'Expiration': {exp!r}"
        "}))"
    )
    cmd = CommandCredentialProvider(
        [sys.executable, "-c", ok_script],
        provider="s3",
        env={"HELPER_SECRET": "ISO_SECRET_VAL"},
        inherit_env=False,
    )
    assert "ISO_SECRET_VAL" not in repr(cmd)
    assert ok_script not in repr(cmd)
    cred = cmd()
    assert cred["access_key_id"] == "AKIAHELPER12345678"
    assert cred["secret_access_key"] == "ISO_SECRET_VAL"

    # Bad Version != 1 -> StorageAuthError
    bad_ver = CommandCredentialProvider(
        [
            sys.executable,
            "-c",
            'print(\'{"Version": 2, "AccessKeyId": "a", "SecretAccessKey": "b"}\')',
        ],
        provider="s3",
    )
    with pytest.raises(StorageAuthError):
        bad_ver()

    # Non-zero exit writes secret to stderr -> exception MUST NOT contain stderr secret!
    fail_cmd = CommandCredentialProvider(
        [
            sys.executable,
            "-c",
            "import sys; sys.stderr.write('LEAKED_STDERR_SECRET'); sys.exit(7)",
        ],
        provider="s3",
    )
    with pytest.raises(StorageAuthError) as exc_info:
        fail_cmd()
    assert "LEAKED_STDERR_SECRET" not in str(exc_info.value)
    assert "7" in str(exc_info.value)

    # Oversize stdout (> 64 KiB) -> PayloadTooLargeError (killed immediately)
    flood_cmd = CommandCredentialProvider(
        [sys.executable, "-c", "import sys; sys.stdout.write('x' * 200_000)"],
        provider="s3",
    )
    with pytest.raises(PayloadTooLargeError):
        flood_cmd()


# @spec AUTH-CRED-030, AUTH-CRED-031, AUTH-CRED-032, AUTH-CRED-033,
#       AUTH-CRED-040, AUTH-CRED-041, AUTH-CRED-042, AUTH-CRED-043,
#       AUTH-SEC-012, AUTH-SEC-013
def test_presets_cloud_sdk_bridges_and_wiring_into_catalog():
    """Presets wire cleanly into obstore S3Store; optional cloud bridges fail cleanly if absent."""
    r2 = r2_options("acct_123", access_key_id="AK", secret_access_key="SK")
    assert r2["endpoint"] == "https://acct_123.r2.cloudflarestorage.com"
    assert r2["region"] == "auto"
    assert r2["conditional_put"] == "etag"
    assert r2["virtual_hosted_style_request"] is False
    # Wires cleanly into real Catalog + obstore S3Store!
    cat = Catalog("s3://my-r2-bucket/prefix", storage_options=r2, cache=False)
    assert cat.root_uri == "s3://my-r2-bucket/prefix"

    r2_fed = r2_options("acct_123", jurisdiction="fedramp")
    assert r2_fed["endpoint"] == "https://acct_123.fedramp.r2.cloudflarestorage.com"

    b2 = b2_options("us-west-004")
    assert b2["endpoint"] == "https://s3.us-west-004.backblazeb2.com"
    assert b2["conditional_put"] == "etag"

    minio = minio_options("http://127.0.0.1:9000", allow_http=True)
    assert minio["client_options"] == {"allow_http": True}
    assert minio["conditional_put"] == "etag"

    with pytest.raises(StorageConfigError):
        r2_options("bad/account")
    with pytest.raises(StorageConfigError):
        s3_compatible_options(
            "https://s3.example.com",
            access_key_id="AK",
            secret_access_key="SK",
            credential_provider=lambda: {},
        )
    with pytest.raises(StorageConfigError):
        s3_compatible_options("https://s3.example.com", access_key_id="AK")
    with pytest.raises(StorageConfigError):
        minio_options("http://127.0.0.1:9000", allow_http=False)

    # Optional cloud SDKs are not installed in core env -> clean ImportError with install hint
    for factory, extra in (
        (aws_boto3_provider, "kirin[aws]"),
        (google_auth_provider, "kirin[gcp]"),
        (azure_identity_provider, "kirin[azure]"),
    ):
        with pytest.raises(
            ImportError, match=extra.replace("[", r"\[").replace("]", r"\]")
        ):
            factory()


# @spec AUTH-CRED-041, AUTH-CRED-042, AUTH-CRED-043, AUTH-SEC-011
def test_cloud_sdk_bridges_with_mocked_sdks(monkeypatch):
    """Cloud SDK bridges normalize AWS/GCP/Azure credentials and localize naive GCP expiry."""
    import types

    # 1. Mock boto3
    fake_boto3 = types.ModuleType("boto3")
    exp = datetime.now(timezone.utc) + timedelta(hours=1)

    class FakeFrozen:
        access_key = "AKIABOTO1234567890"
        secret_key = "BOTO_SECRET"
        token = "BOTO_TOK"

    class FakeCreds:
        _expiry_time = exp

        def get_frozen_credentials(self):
            return FakeFrozen()

    class FakeSession:
        def __init__(self, profile_name=None, region_name=None):
            self.profile_name = profile_name

        def get_credentials(self):
            return FakeCreds()

    fake_boto3.Session = FakeSession  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3)

    aws_p = aws_boto3_provider(profile="dev")
    aws_cred = aws_p()
    assert aws_cred["access_key_id"] == "AKIABOTO1234567890"
    assert aws_cred["secret_access_key"] == "BOTO_SECRET"
    assert aws_cred["expires_at"] == exp
    assert "BOTO_SECRET" not in repr(aws_p)

    # 2. Mock google.auth (returning naive UTC expiry!)
    fake_google = types.ModuleType("google")
    fake_gauth = types.ModuleType("google.auth")
    fake_gtrans = types.ModuleType("google.auth.transport")
    fake_greq = types.ModuleType("google.auth.transport.requests")

    class FakeGCreds:
        def __init__(self):
            self.token = None
            self.expiry = None
            self.refreshes = 0

        def refresh(self, request):
            self.refreshes += 1
            self.token = "GCP_BEARER_TOK"
            self.expiry = (datetime.now(timezone.utc) + timedelta(hours=1)).replace(
                tzinfo=None
            )  # naive UTC like real google-auth!

    fake_gauth.default = lambda scopes=None: (FakeGCreds(), "proj")  # type: ignore[attr-defined]
    fake_greq.Request = lambda: object()  # type: ignore[attr-defined]
    fake_google.auth = fake_gauth  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "google", fake_google)
    monkeypatch.setitem(sys.modules, "google.auth", fake_gauth)
    monkeypatch.setitem(sys.modules, "google.auth.transport", fake_gtrans)
    monkeypatch.setitem(sys.modules, "google.auth.transport.requests", fake_greq)

    gcp_p = google_auth_provider()
    gcp_cred = gcp_p()
    assert gcp_cred["token"] == "GCP_BEARER_TOK"
    assert gcp_cred["expires_at"].tzinfo == timezone.utc
    assert "GCP_BEARER_TOK" not in repr(gcp_p)

    # 3. Mock azure.identity
    fake_azure = types.ModuleType("azure")
    fake_az_id = types.ModuleType("azure.identity")

    class FakeToken:
        token = "AZURE_BEARER_TOK"
        expires_on = (datetime.now(timezone.utc) + timedelta(hours=1)).timestamp()

    class FakeDefaultAz:
        def get_token(self, *scopes):
            return FakeToken()

    fake_az_id.DefaultAzureCredential = FakeDefaultAz  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "azure", fake_azure)
    monkeypatch.setitem(sys.modules, "azure.identity", fake_az_id)

    az_p = azure_identity_provider()
    az_cred = az_p()
    assert az_cred["token"] == "AZURE_BEARER_TOK"
    assert az_cred["expires_at"].tzinfo == timezone.utc
    assert "AZURE_BEARER_TOK" not in repr(az_p)
