# API reference

The contract of the HTTP API is the OpenAPI 3.1 document
[`schemas/openapi-v1.json`](https://github.com/specivo/specivo-speech/blob/main/schemas/openapi-v1.json)
in the repository. A running API serves the same document at `GET /v1/openapi.json`, without a
key (unless the operator set `API_DOCS_ENABLED=false`); open it in any OpenAPI viewer. A test
fails when the checked-in document and the code disagree, and CI refuses a change that removes
anything from it, so inside `/v1` fields, endpoints and values are only added.

`POST /v1/recognize` (added in 0.2.0) and `GET /v1/recognize/status` (added in 0.3.0) are part
of this document, but the realtime worker serves them, not the API process; see [Realtime recognition](integrators/realtime.md). The guides in the
[integrator section](integrators/index.md) explain how the operations fit together.

Added in 0.3.0: `GET /v1/usage` and `GET /v1/quotas` ([Rate limits and
quotas](integrators/limits.md)), `GET /v1/edits/{id}/time-map` ([Edits](integrators/edits.md#a-chain-of-edits)),
`POST /v1/webhook-endpoints/{id}/revoke-previous-secret` ([Webhooks](integrators/webhooks.md#rotate-the-secret)),
`GET /v1/admin/audit-log` ([Audit log](security/audit-log.md)), `GET /v1/recognize/status`, and
`GET /metrics` on the service port with an `operator` key. The `RateLimit` and `RateLimit-Policy`
response headers are described once, as components of the document.

Added in 0.4.0: a JSON body on `POST /v1/files` ([Fetch by URL](integrators/fetch-by-url.md)) and the
`/v1/vendor-credentials` routes ([Remote engines](operators/remote-engines.md#credentials)).

<!-- openapi-reference -->
