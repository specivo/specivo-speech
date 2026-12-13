"""``POST /v1/files`` with a JSON body ``{"url": ...}``: a file whose content the housekeeper
fetches. Added in 0.4.0.

The API never connects to the URL. It checks, in this order:

1. ``URL_FETCH_ENABLED``: off (the default) is 422 ``url_not_allowed`` (``details.reason``
   ``disabled``);
2. ``SPEECH_SECRET_KEY``: without it the URL cannot be stored sealed, 503
   ``url_fetch_unavailable``;
3. the URL's syntax and scheme (``net.egress.parse_url``: no user name, fragment,
   control characters; ``https``, or ``http`` only with ``URL_FETCH_ALLOW_HTTP_LOOPBACK`` for
   local use): 422 ``url_not_allowed``, reason ``invalid_url`` or
   ``scheme_not_allowed``;
4. the allow-list (``core.url_prefixes``: a deployment prefix and a tenant prefix): 422
   ``url_not_allowed``, reason ``not_on_allow_list``;
5. ``ttl_seconds`` within the source cap, the tenant's storage quota (one byte: the size is
   not known yet; the housekeeper checks again with the real size).

Then, in one transaction: a ``pending`` source file, its ``url_fetches`` row with the URL
sealed (bound to tenant and file) and its host, and the idempotency key's completion. The
answer is 201 with the file, ``status: pending`` and ``fetch.status: pending``. The
idempotency fingerprint covers the URL and the fields, so the same key with another URL is
409 ``idempotency_key_reused``.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from fastapi import Request
from sqlalchemy import Connection

from specivo_speech.api.v1.errors import ApiError, ErrorCode
from specivo_speech.api.v1.idempotency import IdempotentCreate, fingerprint
from specivo_speech.api.v1.render import file_resource
from specivo_speech.api.v1.schemas.files import FileFetchRequest
from specivo_speech.api.v1.services import admission, forms, retention
from specivo_speech.api.v1.services.creates import FILE, Answer, file_location, idempotent
from specivo_speech.core import url_prefixes
from specivo_speech.core.ids import new_id
from specivo_speech.core.retention import source_expiry
from specivo_speech.core.secrets import SecretBox, secret_box
from specivo_speech.core.settings import Settings
from specivo_speech.core.tenant import TenantContext
from specivo_speech.net import egress
from specivo_speech.store.engine import abegin
from specivo_speech.store.repos import files, tenants, url_fetches
from specivo_speech.store.repos.idempotency import Created
from specivo_speech.urlfetch import sealing

_REASON_MESSAGES = {
    "disabled": "Fetch by URL is off in this deployment.",
    "invalid_url": "The URL is not valid.",
    "scheme_not_allowed": "Only https URLs can be fetched.",
    "not_on_allow_list": "The URL is not on this tenant's allow-list.",
}


def not_allowed(reason: str) -> ApiError:
    return ApiError(422, ErrorCode.URL_NOT_ALLOWED, _REASON_MESSAGES[reason], details={"reason": reason})


def _box(settings: Settings) -> SecretBox:
    if not settings.url_fetch_enabled:
        raise not_allowed("disabled")
    box = secret_box(*settings.secret_keys())
    if box is None:
        message = "Fetch by URL needs SPEECH_SECRET_KEY, which this deployment does not set."
        raise ApiError(503, ErrorCode.URL_FETCH_UNAVAILABLE, message)
    return box


def _target(url: str, settings: Settings) -> egress.Target:
    try:
        target = egress.parse_url(url)
    except egress.EgressRefused as exc:
        raise not_allowed("scheme_not_allowed" if exc.code == "scheme_not_allowed" else "invalid_url") from None
    if target.scheme != "https" and not settings.url_fetch_allow_http_loopback:
        raise not_allowed("scheme_not_allowed")
    return target


def check_allowed(conn: Connection, tenant: TenantContext, settings: Settings, target: egress.Target) -> None:
    """422 ``url_not_allowed`` unless the URL matches a prefix of the deployment and one of
    the tenant."""
    own = tenants.get_own(conn, tenant)
    inherit = settings.url_fetch_tenant_default == "inherit"
    allow = url_prefixes.allow_list(
        settings.url_fetch_prefixes,
        inherit,
        own.policy if own else None,
        http_loopback=settings.url_fetch_allow_http_loopback,
    )
    if not allow.allows(target.scheme, target.host, target.port, target.path):
        raise not_allowed("not_on_allow_list")


@dataclass
class _UrlCreate:
    tenant: TenantContext
    settings: Settings
    idem: IdempotentCreate
    box: SecretBox
    body: FileFetchRequest
    target: egress.Target
    request_hash: str

    def insert(self, conn: Connection, tenant: TenantContext) -> Answer:
        check_allowed(conn, tenant, self.settings, self.target)
        admission.check_storage(conn, tenant, self.settings, 1)
        own = retention.periods(conn, tenant, self.settings)
        expiry = source_expiry(own, self.body.ttl_seconds)
        file_id: uuid.UUID = new_id()
        row = files.create_pending(
            conn,
            tenant,
            files.NewPendingFile(
                id=file_id,
                filename=self.body.filename,
                client_ref=self.body.client_ref,
                metadata=self.body.metadata,
                keep_secs=expiry.keep_secs,
                after_use=expiry.after_use,
                notify_before_expiry=self.body.notify_before_expiry,
            ),
        )
        sealed = sealing.seal(self.box, self.body.url, tenant.tenant_id, file_id)
        state = url_fetches.add(conn, tenant, file_id, sealed, self.target.host)
        self.idem.complete(conn, Created(FILE, row.id, 201, self.request_hash))
        return Answer(201, file_resource(row, state), file_location(row.id))

    async def create(self) -> Answer:
        async with abegin(self.tenant) as conn:
            return await conn.run_sync(self.insert, self.tenant)


async def create(request: Request, tenant: TenantContext, settings: Settings, idem: IdempotentCreate) -> Answer:
    """The JSON create of ``POST /v1/files`` (``idem.precheck`` done by the caller)."""
    box = _box(settings)  # off, or no secret key: answered before the body is read
    body = await forms.json_body(request, FileFetchRequest)
    target = _target(body.url, settings)
    retention.check_ttl(settings, body.ttl_seconds, location="body")
    given = body.model_dump(mode="json", exclude={"notify_before_expiry"} if body.notify_before_expiry else None)
    request_hash = fingerprint(idem.operation, given)  # as before the field, unless it is used
    work = _UrlCreate(tenant, settings, idem, box, body, target, request_hash)

    async def known() -> str:
        return request_hash

    return await idempotent(idem, known_hash=request_hash, fingerprint_body=known, create=work.create)
