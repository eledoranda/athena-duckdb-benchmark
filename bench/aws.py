"""boto3 session and small account helpers."""

from functools import lru_cache

import boto3
from botocore.config import Config

# Retry throttling and transient errors (long benchmark runs make thousands of calls).
RETRY_CONFIG = Config(retries={"max_attempts": 10, "mode": "adaptive"})

from bench.config import Settings


@lru_cache(maxsize=1)
def _session(profile: str | None, region: str) -> boto3.Session:
    return boto3.Session(profile_name=profile, region_name=region)


def session(settings: Settings) -> boto3.Session:
    """One shared session per profile/region (uses the SSO profile from .env)."""
    return _session(settings.aws_profile, settings.aws_region)


def client(settings: Settings, service: str):
    return session(settings).client(service, config=RETRY_CONFIG)


def account_id(settings: Settings) -> str:
    return client(settings, "sts").get_caller_identity()["Account"]


def bucket_name(settings: Settings) -> str:
    """BUCKET_NAME from .env, or <prefix>-<account>-<region>."""
    if settings.bucket_name:
        return settings.bucket_name
    return f"{settings.project_prefix}-{account_id(settings)}-{settings.aws_region}"
