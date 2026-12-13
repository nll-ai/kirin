"""Optional cloud SDK credential bridges (lazy imports; zero obstore imports).

@spec AUTH-CRED-040, AUTH-CRED-041, AUTH-CRED-042, AUTH-CRED-043,
      AUTH-SEC-011, AUTH-SEC-012
"""

from __future__ import annotations

import threading
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any

from kirin.auth.types import CredentialCallable, SingleFlightCredentialCache
from kirin.exceptions import StorageAuthError, StorageConfigError
from kirin.storage.sanitize import scrub_error_text


class NamedCredentialCallable:
    """Callable wrapper providing a safe redacted repr."""

    def __init__(self, label: str, fn: CredentialCallable) -> None:
        self.label = label
        self.fn = fn

    def __call__(self) -> dict[str, Any]:
        return self.fn()

    def __repr__(self) -> str:
        return self.label


def aws_boto3_provider(
    *,
    profile: str | None = None,
    region: str | None = None,
    role_arn: str | None = None,
    role_session_name: str = "kirin-session",
    external_id: str | None = None,
    duration_seconds: int = 3600,
    session: Any | None = None,
) -> CredentialCallable:
    """Create an S3 credential provider backed by optional boto3 (kirin[aws])."""
    try:
        import boto3  # type: ignore[import-not-found]
    except ImportError as exc:
        raise ImportError(
            "aws_boto3_provider requires optional extra 'kirin[aws]': "
            "install with `pip install kirin[aws]`"
        ) from exc

    if session is not None and profile is not None:
        raise StorageConfigError("Cannot pass both 'session' and 'profile'")
    if type(duration_seconds) is not int or not (900 <= duration_seconds <= 43200):
        raise ValueError("duration_seconds must be an int in [900, 43200]")

    active_session = (
        session
        if session is not None
        else boto3.Session(profile_name=profile, region_name=region)
    )
    sts_cache = SingleFlightCredentialCache()
    session_lock = threading.Lock()

    def fetch() -> dict[str, Any]:
        try:
            if role_arn is not None:

                def assume() -> dict[str, Any]:
                    sts = active_session.client("sts", region_name=region)
                    kwargs: dict[str, Any] = {
                        "RoleArn": role_arn,
                        "RoleSessionName": role_session_name,
                        "DurationSeconds": duration_seconds,
                    }
                    if external_id is not None:
                        kwargs["ExternalId"] = external_id
                    resp = sts.assume_role(**kwargs)
                    creds = resp["Credentials"]
                    exp = creds.get("Expiration")
                    exp_utc = (
                        exp.astimezone(timezone.utc)
                        if isinstance(exp, datetime) and exp.tzinfo is not None
                        else (
                            exp.replace(tzinfo=timezone.utc)
                            if isinstance(exp, datetime)
                            else None
                        )
                    )
                    return {
                        "access_key_id": creds["AccessKeyId"],
                        "secret_access_key": creds["SecretAccessKey"],
                        "token": creds.get("SessionToken"),
                        "expires_at": exp_utc,
                    }

                return sts_cache.get_or_fetch(assume)

            with session_lock:
                creds = active_session.get_credentials()
                if creds is None:
                    raise StorageAuthError("boto3 session resolved no AWS credentials")
                frozen = creds.get_frozen_credentials()
                raw_exp = getattr(creds, "_expiry_time", None)
            if isinstance(raw_exp, datetime):
                exp_utc = (
                    raw_exp.astimezone(timezone.utc)
                    if raw_exp.tzinfo is not None
                    else raw_exp.replace(tzinfo=timezone.utc)
                )
            else:
                exp_utc = None
            return {
                "access_key_id": frozen.access_key,
                "secret_access_key": frozen.secret_key,
                "token": frozen.token,
                "expires_at": exp_utc,
            }
        except StorageAuthError:
            raise
        except Exception as exc:
            raise StorageAuthError(
                f"AWS boto3 credential resolution failed: "
                f"{type(exc).__name__}: {scrub_error_text(str(exc))}"
            ) from None

    label = f"AwsBoto3Provider(profile={profile!r}, role_arn={role_arn!r})"
    return NamedCredentialCallable(label, fetch)


def google_auth_provider(
    *,
    credentials: Any | None = None,
    scopes: Sequence[str] = ("https://www.googleapis.com/auth/devstorage.read_write",),
    impersonate_service_account: str | None = None,
    lifetime_seconds: int = 3600,
) -> CredentialCallable:
    """Create a GCS credential provider backed by optional google-auth (kirin[gcp])."""
    try:
        import google.auth  # type: ignore[import-not-found]
        from google.auth.transport.requests import (  # type: ignore[import-not-found]
            Request,
        )
    except ImportError as exc:
        raise ImportError(
            "google_auth_provider requires optional extra 'kirin[gcp]': "
            "install with `pip install kirin[gcp]`"
        ) from exc

    try:
        if credentials is None:
            base_creds, _ = google.auth.default(scopes=list(scopes))
        else:
            base_creds = credentials

        if impersonate_service_account is not None:
            from google.auth import (  # type: ignore[import-not-found]
                impersonated_credentials,
            )

            active_creds = impersonated_credentials.Credentials(
                source_credentials=base_creds,
                target_principal=impersonate_service_account,
                target_scopes=list(scopes),
                lifetime=lifetime_seconds,
            )
        else:
            active_creds = base_creds
    except Exception as exc:
        raise StorageAuthError(
            f"Google auth initialization failed: "
            f"{type(exc).__name__}: {scrub_error_text(str(exc))}"
        ) from None

    sf_cache = SingleFlightCredentialCache()

    def refresh_once() -> dict[str, Any]:
        try:
            active_creds.refresh(Request())
            token = active_creds.token
            if type(token) is not str or not token:
                raise StorageAuthError("google-auth returned empty bearer token")
            raw_exp = getattr(active_creds, "expiry", None)
            if isinstance(raw_exp, datetime):
                exp_utc: datetime | None = (
                    raw_exp.astimezone(timezone.utc)
                    if raw_exp.tzinfo is not None
                    else raw_exp.replace(tzinfo=timezone.utc)
                )
            else:
                exp_utc = None
            return {"token": token, "expires_at": exp_utc}
        except StorageAuthError:
            raise
        except Exception as exc:
            raise StorageAuthError(
                f"Google auth credential refresh failed: "
                f"{type(exc).__name__}: {scrub_error_text(str(exc))}"
            ) from None

    label = f"GoogleAuthProvider(impersonate={impersonate_service_account!r})"
    return NamedCredentialCallable(label, lambda: sf_cache.get_or_fetch(refresh_once))


def azure_identity_provider(
    *,
    credential: Any | None = None,
    scopes: Sequence[str] = ("https://storage.azure.com/.default",),
) -> CredentialCallable:
    """Create an Azure credential provider backed by optional azure-identity (kirin[azure])."""
    try:
        from azure.identity import (  # type: ignore[import-not-found]
            DefaultAzureCredential,
        )
    except ImportError as exc:
        raise ImportError(
            "azure_identity_provider requires optional extra 'kirin[azure]': "
            "install with `pip install kirin[azure]`"
        ) from exc

    try:
        active_cred = credential if credential is not None else DefaultAzureCredential()
    except Exception as exc:
        raise StorageAuthError(
            f"Azure identity initialization failed: "
            f"{type(exc).__name__}: {scrub_error_text(str(exc))}"
        ) from None
    scope_tuple = tuple(scopes)

    def fetch() -> dict[str, Any]:
        try:
            access_token = active_cred.get_token(*scope_tuple)
            token = access_token.token
            if type(token) is not str or not token:
                raise StorageAuthError("azure-identity returned empty bearer token")
            exp_utc = datetime.fromtimestamp(access_token.expires_on, tz=timezone.utc)
            return {"token": token, "expires_at": exp_utc}
        except StorageAuthError:
            raise
        except Exception as exc:
            raise StorageAuthError(
                f"Azure identity token acquisition failed: "
                f"{type(exc).__name__}: {scrub_error_text(str(exc))}"
            ) from None

    label = f"AzureIdentityProvider(credential={type(active_cred).__name__})"
    return NamedCredentialCallable(label, fetch)
