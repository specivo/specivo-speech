"""The key layout of the blob store: the one module that builds and reads keys.

Every key is made of ids the service generated, under the tenant's prefix::

    t/<tenant_id>/files/<file_id>/content          media: sources (later conversions, edits)
    t/<tenant_id>/transcripts/<transcript_id>.json.zst transcripts (zstd JSON)
    t/<tenant_id>/work/<job_id>/<name>             a job's scratch output, gone with the job

No client file name, no extension from the client. Everything of one tenant is under
``t/<tenant_id>/``, so a tenant purge is a prefix delete. ``validate`` is the store's
own check on every key it is given: plain segments only, so a key can never name a
path outside the store's directory or prefix.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Literal

from specivo_speech.core.tenant import TenantContext

ROOT = "t/"
_CONTENT = "content"
_TRANSCRIPT_SUFFIX = ".json.zst"
# One key segment: starts with a letter or digit (so never "." or ".."), then letters,
# digits, ".", "_" and "-".
_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}")
MAX_KEY_LENGTH = 512

Kind = Literal["file", "transcript", "work"]


class InvalidKey(ValueError):
    """A key outside the layout's alphabet (an empty segment, "..", a leading "/")."""


class KeyOutsideTenant(ValueError):
    """A key of another tenant given where one tenant's keys are expected."""


def tenant_prefix(tenant: TenantContext) -> str:
    return f"{ROOT}{tenant.tenant_id}/"


def file_content(tenant: TenantContext, file_id: uuid.UUID) -> str:
    """A file's content, alone in a directory of its own (``files/<id>/``)."""
    return f"{tenant_prefix(tenant)}files/{file_id}/{_CONTENT}"


def transcript(tenant: TenantContext, transcript_id: uuid.UUID) -> str:
    return f"{tenant_prefix(tenant)}transcripts/{transcript_id}{_TRANSCRIPT_SUFFIX}"


def work_prefix(tenant: TenantContext, job_id: uuid.UUID) -> str:
    """Everything a job keeps between its attempts (stage checkpoints), ending in "/"."""
    return f"{tenant_prefix(tenant)}work/{job_id}/"


def work(tenant: TenantContext, job_id: uuid.UUID, name: str) -> str:
    """One of the job's work blobs; ``name`` is the service's own (a stage name plus a
    suffix), never a client's."""
    return validate(f"{work_prefix(tenant, job_id)}{name}")


def validate(key: str) -> str:
    """``key`` when it is a well-formed key; ``InvalidKey`` otherwise."""
    if not key or len(key) > MAX_KEY_LENGTH or not all(_SEGMENT.fullmatch(s) for s in key.split("/")):
        raise InvalidKey("blob key is not a plain relative key")
    return key


def validate_prefix(prefix: str) -> str:
    """A listing prefix: empty, or a key's beginning (it may end with "/")."""
    if prefix:
        validate(prefix.removesuffix("/"))
    return prefix


def check_tenant(tenant: TenantContext, key: str) -> str:
    """``key`` when it is under the tenant's prefix; ``KeyOutsideTenant`` otherwise."""
    validate(key)
    if not key.startswith(tenant_prefix(tenant)):
        raise KeyOutsideTenant("blob key belongs to another tenant")
    return key


@dataclass(frozen=True, slots=True)
class ParsedKey:
    tenant_id: uuid.UUID
    kind: Kind
    # The id the key was built from: the file, transcript or job.
    id: uuid.UUID


def _uuid(text: str) -> uuid.UUID | None:
    try:
        value = uuid.UUID(text)
    except ValueError:
        return None
    return value if str(value) == text else None


def parse(key: str) -> ParsedKey | None:
    """What a key of the layout points at; None for any key the layout does not make."""
    parts = key.split("/")
    if len(parts) < 4 or parts[0] != ROOT.rstrip("/"):
        return None
    tenant_id = _uuid(parts[1])
    if tenant_id is None:
        return None
    match parts[2:]:
        case ["files", file_id, "content"]:
            return _parsed(tenant_id, "file", file_id)
        case ["transcripts", name] if name.endswith(_TRANSCRIPT_SUFFIX):
            return _parsed(tenant_id, "transcript", name.removesuffix(_TRANSCRIPT_SUFFIX))
        case ["work", job_id, _name]:
            return _parsed(tenant_id, "work", job_id)
    return None


def _parsed(tenant_id: uuid.UUID, kind: Kind, text: str) -> ParsedKey | None:
    found = _uuid(text)
    return ParsedKey(tenant_id, kind, found) if found is not None else None
