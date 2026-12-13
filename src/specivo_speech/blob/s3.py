"""Blobs in S3-compatible object storage: required when workers run on several hosts.

Uses boto3 (the optional extra ``s3``); this module is the only one that imports it.
Configuration: endpoint (empty: AWS), region, bucket, path-style or virtual-host
addressing, credentials (empty: boto3's own chain, e.g. an instance role), and an
optional key prefix so the service can share a bucket.

- **Put:** a source up to one part (``S3_PART_SIZE_MB``) is one ``PutObject``; a longer
  one is a multipart upload, one part in memory at a time, aborted on any error
  (``TooLarge`` included). An object appears only when its upload completes, so a
  reader never sees a partial blob. An upload a crash left open is aborted by
  ``sweep_incomplete``.
- **Checksums:** requests carry checksums only where S3 requires them (botocore's
  ``when_required``): several S3-compatible servers refuse the newer default ones.
- The client is thread-safe and made once per store.
"""

from __future__ import annotations

import io
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, BinaryIO

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from specivo_speech.blob import keys
from specivo_speech.blob.base import MAX_PRESIGN_SECS, BlobInfo, BlobNotFound, BlobStore, Metered, StoredBlob

MIB = 1024 * 1024
# S3's smallest part (all but the last) and its largest part count.
MIN_PART_BYTES = 5 * MIB
MAX_PARTS = 10_000
_NOT_FOUND = {"404", "NoSuchKey", "NotFound"}
# A range of an empty object.
_EMPTY = {"416", "InvalidRange"}


@dataclass(frozen=True)
class S3Config:
    bucket: str
    endpoint_url: str | None = None
    region: str = "us-east-1"
    # "path": https://host/bucket/key (most self-hosted servers); "virtual":
    # https://bucket.host/key (AWS's default).
    addressing_style: str = "path"
    access_key_id: str | None = field(default=None, repr=False)
    secret_access_key: str | None = field(default=None, repr=False)
    key_prefix: str = ""
    part_size: int = 16 * MIB
    # A CA bundle file for an endpoint with a private certificate authority.
    ca_bundle: str | None = None
    connect_timeout: float = 10.0
    read_timeout: float = 60.0
    max_attempts: int = 5


def make_client(config: S3Config) -> Any:
    return boto3.client(
        "s3",
        endpoint_url=config.endpoint_url or None,
        region_name=config.region,
        aws_access_key_id=config.access_key_id or None,
        aws_secret_access_key=config.secret_access_key or None,
        verify=config.ca_bundle or None,
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": config.addressing_style},
            retries={"max_attempts": config.max_attempts, "mode": "standard"},
            connect_timeout=config.connect_timeout,
            read_timeout=config.read_timeout,
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        ),
    )


def _not_found(exc: ClientError) -> bool:
    return str(exc.response.get("Error", {}).get("Code")) in _NOT_FOUND


class _Body(io.RawIOBase):
    """A ``GetObject`` body as a raw stream (``io.BufferedReader`` wraps it)."""

    def __init__(self, body: Any) -> None:
        self._body = body

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        data = self._body.read(len(buffer))
        buffer[: len(data)] = data
        return len(data)

    def close(self) -> None:
        if not self.closed:
            self._body.close()
        super().close()


class S3BlobStore(BlobStore):
    kind = "s3"

    def __init__(self, config: S3Config, scratch_dir: Any = None, client: Any = None) -> None:
        super().__init__(scratch_dir)
        if config.part_size < MIN_PART_BYTES:
            raise ValueError(f"S3 part size must be at least {MIN_PART_BYTES} bytes")
        self.config = config
        self.bucket = config.bucket
        self.prefix = config.key_prefix
        self.client = client or make_client(config)

    def _k(self, key: str) -> str:
        return self.prefix + key

    # -- write -----------------------------------------------------------------

    def _put(self, key: str, source: Metered) -> StoredBlob:
        first = source.read_full(self.config.part_size)
        if len(first) < self.config.part_size:
            self.client.put_object(Bucket=self.bucket, Key=self._k(key), Body=first)
            return source.stored()
        return self._put_multipart(key, source, first)

    def _put_multipart(self, key: str, source: Metered, first: bytes) -> StoredBlob:
        upload_id = self.client.create_multipart_upload(Bucket=self.bucket, Key=self._k(key))["UploadId"]
        try:
            parts = []
            chunk = first
            while chunk:
                number = len(parts) + 1
                if number > MAX_PARTS:
                    raise ValueError("blob needs more than 10000 parts: raise S3_PART_SIZE_MB")
                etag = self.client.upload_part(
                    Bucket=self.bucket, Key=self._k(key), UploadId=upload_id, PartNumber=number, Body=chunk
                )["ETag"]
                parts.append({"ETag": etag, "PartNumber": number})
                chunk = source.read_full(self.config.part_size)
            self.client.complete_multipart_upload(
                Bucket=self.bucket, Key=self._k(key), UploadId=upload_id, MultipartUpload={"Parts": parts}
            )
        except BaseException:
            self._abort(key, upload_id)
            raise
        return source.stored()

    def _abort(self, key: str, upload_id: str) -> None:
        try:
            self.client.abort_multipart_upload(Bucket=self.bucket, Key=self._k(key), UploadId=upload_id)
        except Exception:  # the sweep aborts it later
            pass

    # -- read ------------------------------------------------------------------

    def _open(self, key: str) -> BinaryIO:
        try:
            body = self.client.get_object(Bucket=self.bucket, Key=self._k(key))["Body"]
        except ClientError as exc:
            if _not_found(exc):
                raise BlobNotFound(key) from exc
            raise
        return io.BufferedReader(_Body(body), buffer_size=MIB)

    def _read_head(self, key: str, size: int) -> bytes:
        try:
            got = self.client.get_object(Bucket=self.bucket, Key=self._k(key), Range=f"bytes=0-{size - 1}")
        except ClientError as exc:
            if _not_found(exc):
                raise BlobNotFound(key) from exc
            if str(exc.response.get("Error", {}).get("Code")) in _EMPTY:
                return b""
            raise
        with io.BufferedReader(_Body(got["Body"])) as stream:
            return stream.read(size)  # a server may ignore the range and send everything

    def _stat(self, key: str) -> BlobInfo | None:
        try:
            head = self.client.head_object(Bucket=self.bucket, Key=self._k(key))
        except ClientError as exc:
            if _not_found(exc):
                return None
            raise
        return BlobInfo(key=key, size=int(head["ContentLength"]), modified=head["LastModified"])

    def presign_get(self, key: str, ttl_secs: int, download_name: str = "download") -> str | None:
        super().presign_get(key, ttl_secs, download_name)  # checks the key
        expires = max(1, min(int(ttl_secs), MAX_PRESIGN_SECS))
        params = {
            "Bucket": self.bucket,
            "Key": self._k(key),
            # The URL downloads, never renders: a browser opening it saves an opaque file.
            "ResponseContentDisposition": f'attachment; filename="{download_name}"',
            "ResponseContentType": "application/octet-stream",
        }
        return self.client.generate_presigned_url("get_object", Params=params, ExpiresIn=expires)

    # -- delete and list -----------------------------------------------------------

    def _delete(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=self._k(key))

    def _list(self, prefix: str, start_after: str | None) -> Iterator[BlobInfo]:
        args: dict[str, Any] = {"Bucket": self.bucket, "Prefix": self._k(prefix)}
        if start_after is not None:
            args["StartAfter"] = self._k(start_after)
        for page in self.client.get_paginator("list_objects_v2").paginate(**args):
            for obj in page.get("Contents", []):
                yield BlobInfo(key=obj["Key"][len(self.prefix) :], size=int(obj["Size"]), modified=obj["LastModified"])

    def _sweep_incomplete(self, older_than: datetime, limit: int) -> int:
        """Only uploads under the service's own keys (``<prefix>t/``): never anything
        else in the bucket."""
        aborted = 0
        args = {"Bucket": self.bucket, "Prefix": self._k(keys.ROOT)}
        for page in self.client.get_paginator("list_multipart_uploads").paginate(**args):
            for upload in page.get("Uploads", []):
                if aborted >= limit:
                    return aborted
                if upload["Initiated"] < older_than:
                    self.client.abort_multipart_upload(
                        Bucket=self.bucket, Key=upload["Key"], UploadId=upload["UploadId"]
                    )
                    aborted += 1
        return aborted
