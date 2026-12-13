"""Pluggable authentication providers, S3-compatible presets, and HttpProxyBackend.

@spec AUTH-SEC-012, AUTH-SEC-013
"""

from __future__ import annotations

from kirin.auth.cloud import (
    aws_boto3_provider,
    azure_identity_provider,
    google_auth_provider,
)
from kirin.auth.command import CommandCredentialProvider
from kirin.auth.http_proxy import HttpProxyBackend, ProxyStreamReader
from kirin.auth.http_vendor import HttpCredentialProvider
from kirin.auth.presets import (
    b2_options,
    minio_options,
    r2_options,
    s3_compatible_options,
)
from kirin.auth.types import (
    ConditionalPutMode,
    CredentialCallable,
    HeadersSource,
    TokenSource,
    VendorProviderKind,
)

__all__ = [
    "CommandCredentialProvider",
    "ConditionalPutMode",
    "CredentialCallable",
    "HeadersSource",
    "HttpCredentialProvider",
    "HttpProxyBackend",
    "ProxyStreamReader",
    "TokenSource",
    "VendorProviderKind",
    "aws_boto3_provider",
    "azure_identity_provider",
    "b2_options",
    "google_auth_provider",
    "minio_options",
    "r2_options",
    "s3_compatible_options",
]
