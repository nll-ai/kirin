"""Ergonomic storage_options presets for Cloudflare R2, MinIO, Backblaze B2, and S3-compatible stores.

@spec AUTH-CRED-030, AUTH-CRED-031, AUTH-CRED-032, AUTH-CRED-033,
      AUTH-SEC-001, AUTH-SEC-002
"""

from __future__ import annotations

import re
from typing import Any, Literal

from loguru import logger

from kirin.auth.types import (
    ConditionalPutMode,
    CredentialCallable,
    validate_http_url,
)
from kirin.exceptions import StorageConfigError

R2_ACCOUNT_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
B2_REGION_RE = re.compile(r"[a-z0-9-]+")


def s3_compatible_options(
    endpoint: str,
    *,
    access_key_id: str | None = None,
    secret_access_key: str | None = None,
    session_token: str | None = None,
    credential_provider: CredentialCallable | None = None,
    region: str = "us-east-1",
    allow_http: bool = False,
    virtual_hosted_style_request: bool = False,
    conditional_put: ConditionalPutMode = "etag",
) -> dict[str, Any]:
    """Build validated obstore S3 storage_options for any S3-compatible endpoint."""
    if type(allow_http) is not bool:
        raise ValueError("allow_http must be a bool")
    if type(virtual_hosted_style_request) is not bool:
        raise ValueError("virtual_hosted_style_request must be a bool")
    if conditional_put not in ("etag", "none"):
        raise ValueError(
            f"conditional_put must be 'etag' or 'none', got {conditional_put!r}"
        )
    if conditional_put == "none":
        logger.warning(
            "conditional_put='none' disables CAS writes; commits will fail on this store"
        )
    if type(region) is not str or not region:
        raise StorageConfigError("region must be a non-empty str")

    norm_endpoint, _ = validate_http_url(
        endpoint, allow_http=allow_http, component="s3_compatible_options"
    )

    has_static = any(
        v is not None for v in (access_key_id, secret_access_key, session_token)
    )
    if has_static and credential_provider is not None:
        raise StorageConfigError(
            "Cannot pass both static credentials and credential_provider"
        )
    if (access_key_id is None) != (secret_access_key is None):
        raise StorageConfigError(
            "Both access_key_id and secret_access_key must be provided together"
        )
    if session_token is not None and access_key_id is None:
        raise StorageConfigError(
            "session_token requires both access_key_id and secret_access_key"
        )

    opts: dict[str, Any] = {
        "endpoint": norm_endpoint,
        "region": region,
        "virtual_hosted_style_request": virtual_hosted_style_request,
        "conditional_put": conditional_put,
    }
    if access_key_id is not None and secret_access_key is not None:
        opts["access_key_id"] = access_key_id
        opts["secret_access_key"] = secret_access_key
        if session_token is not None:
            opts["session_token"] = session_token
    if credential_provider is not None:
        opts["credential_provider"] = credential_provider
    if allow_http:
        opts["client_options"] = {"allow_http": True}
    return opts


def r2_options(
    account_id: str,
    *,
    access_key_id: str | None = None,
    secret_access_key: str | None = None,
    session_token: str | None = None,
    credential_provider: CredentialCallable | None = None,
    jurisdiction: Literal["default", "eu", "fedramp"] = "default",
    conditional_put: ConditionalPutMode = "etag",
) -> dict[str, Any]:
    """Build storage_options for Cloudflare R2."""
    if type(account_id) is not str or not R2_ACCOUNT_RE.fullmatch(account_id):
        raise StorageConfigError(f"Invalid Cloudflare R2 account_id: {account_id!r}")
    if jurisdiction == "default":
        endpoint = f"https://{account_id}.r2.cloudflarestorage.com"
    elif jurisdiction == "eu":
        endpoint = f"https://{account_id}.eu.r2.cloudflarestorage.com"
    elif jurisdiction == "fedramp":
        endpoint = f"https://{account_id}.fedramp.r2.cloudflarestorage.com"
    else:
        raise ValueError(
            f"jurisdiction must be 'default', 'eu', or 'fedramp'; got {jurisdiction!r}"
        )
    return s3_compatible_options(
        endpoint,
        access_key_id=access_key_id,
        secret_access_key=secret_access_key,
        session_token=session_token,
        credential_provider=credential_provider,
        region="auto",
        allow_http=False,
        virtual_hosted_style_request=False,
        conditional_put=conditional_put,
    )


def minio_options(
    endpoint: str,
    *,
    access_key_id: str | None = None,
    secret_access_key: str | None = None,
    session_token: str | None = None,
    credential_provider: CredentialCallable | None = None,
    region: str = "us-east-1",
    allow_http: bool = False,
    conditional_put: ConditionalPutMode = "etag",
) -> dict[str, Any]:
    """Build storage_options for MinIO."""
    return s3_compatible_options(
        endpoint,
        access_key_id=access_key_id,
        secret_access_key=secret_access_key,
        session_token=session_token,
        credential_provider=credential_provider,
        region=region,
        allow_http=allow_http,
        virtual_hosted_style_request=False,
        conditional_put=conditional_put,
    )


def b2_options(
    region: str,
    *,
    access_key_id: str | None = None,
    secret_access_key: str | None = None,
    session_token: str | None = None,
    credential_provider: CredentialCallable | None = None,
    conditional_put: ConditionalPutMode = "etag",
) -> dict[str, Any]:
    """Build storage_options for Backblaze B2 S3-compatible endpoint."""
    if type(region) is not str or not B2_REGION_RE.fullmatch(region):
        raise StorageConfigError(f"Invalid Backblaze B2 region: {region!r}")
    endpoint = f"https://s3.{region}.backblazeb2.com"
    return s3_compatible_options(
        endpoint,
        access_key_id=access_key_id,
        secret_access_key=secret_access_key,
        session_token=session_token,
        credential_provider=credential_provider,
        region=region,
        allow_http=False,
        virtual_hosted_style_request=False,
        conditional_put=conditional_put,
    )
