# API reference

The contract of the HTTP API is the OpenAPI 3.1 document
[`schemas/openapi-v1.json`](https://github.com/specivo/specivo-speech/blob/main/schemas/openapi-v1.json)
in the repository. A running API serves the same document at `GET /v1/openapi.json`, without a
key (unless the operator set `API_DOCS_ENABLED=false`); open it in any OpenAPI viewer. A test
fails when the checked-in document and the code disagree, and CI refuses a change that removes
anything from it, so inside `/v1` fields, endpoints and values are only added.

The realtime worker's `POST /api/v1/recognize` is not part of this document; it is described on
[Realtime recognition](integrators/realtime.md). The guides in the
[integrator section](integrators/index.md) explain how the operations fit together.

<!-- openapi-reference -->
