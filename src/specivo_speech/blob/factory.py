"""The blob store the settings name, made once per process and configuration."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import SecretStr

from specivo_speech.blob.base import BlobStore
from specivo_speech.core.settings import BlobSettings

if TYPE_CHECKING:
    from specivo_speech.blob.s3 import S3Config

_MIB = 1024 * 1024


@dataclass(frozen=True)
class S3Options:
    """The S3 settings as a hashable value (the store cache's key). No boto3 import."""

    bucket: str
    endpoint_url: str | None
    region: str
    addressing_style: str
    access_key_id: str | None = field(repr=False)
    secret_access_key: str | None = field(repr=False)
    key_prefix: str
    part_size: int
    ca_bundle: str | None

    def to_config(self) -> S3Config:
        from specivo_speech.blob.s3 import S3Config

        return S3Config(
            bucket=self.bucket,
            endpoint_url=self.endpoint_url,
            region=self.region,
            addressing_style=self.addressing_style,
            access_key_id=self.access_key_id,
            secret_access_key=self.secret_access_key,
            key_prefix=self.key_prefix,
            part_size=self.part_size,
            ca_bundle=self.ca_bundle,
        )


@dataclass(frozen=True)
class BlobConfig:
    kind: str
    local_dir: str
    scratch_dir: str | None
    s3: S3Options | None = None


def _secret(value: SecretStr | None) -> str | None:
    return value.get_secret_value() if value is not None else None


def config_from(settings: BlobSettings) -> BlobConfig:
    s3 = None
    if settings.blob_store == "s3":
        s3 = S3Options(
            bucket=settings.s3_bucket or "",
            endpoint_url=settings.s3_endpoint_url,
            region=settings.s3_region,
            addressing_style=settings.s3_addressing_style,
            access_key_id=_secret(settings.s3_access_key_id),
            secret_access_key=_secret(settings.s3_secret_access_key),
            key_prefix=settings.s3_key_prefix,
            part_size=settings.s3_part_size_mb * _MIB,
            ca_bundle=settings.s3_ca_bundle,
        )
    return BlobConfig(
        kind=settings.blob_store, local_dir=settings.blob_local_dir, scratch_dir=settings.scratch_dir, s3=s3
    )


@lru_cache(maxsize=8)
def store_for(config: BlobConfig) -> BlobStore:
    """The store of ``config``; the same object for the same configuration (an S3 client
    is made once, not per request)."""
    scratch = Path(config.scratch_dir) if config.scratch_dir else None
    if config.s3 is not None:
        from specivo_speech.blob.s3 import S3BlobStore

        return S3BlobStore(config.s3.to_config(), scratch_dir=scratch)
    from specivo_speech.blob.local import LocalBlobStore

    return LocalBlobStore(config.local_dir, scratch_dir=scratch)


def open_store(settings: BlobSettings, scratch_dir: str | None = None) -> BlobStore:
    """The store of ``settings``; ``scratch_dir`` replaces ``SCRATCH_DIR`` (a daemon's
    own directory under it)."""
    config = config_from(settings)
    if scratch_dir is not None:
        config = replace(config, scratch_dir=scratch_dir)
    return store_for(config)
