"""Which pinned model serves a recognize request, and in which language.

- ``model`` given: that model, when this worker pins it. A model the catalogue knows but
  this worker does not pin: 409 ``model_not_loaded``; an unknown one (or one not allowed
  on this path): 422 ``model_unavailable``. The answer lists the pinned models, never the
  value sent.
- No ``model``: the first pinned model that covers ``language``; without a language the
  first pinned model (the worker's default); with ``auto`` the first pinned model that
  detects the language, else the first.
- The language: as given when the model covers it (else 422 ``unsupported_language``
  with ``details.supported``); without one (or ``auto``) the model detects it, or uses
  its only language; a model of several languages that does not detect asks for one
  (422 ``invalid_params``, field ``language``).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from specivo_speech.api.v1.errors import ApiError, ErrorCode, FieldCode, FieldError, invalid_params
from specivo_speech.registry.catalogue import ModelEntry


@dataclass(frozen=True)
class Route:
    model_id: str
    # The language to recognise in; None: the model detects it.
    language: str | None


def choose(
    pinned: Sequence[ModelEntry], model: str | None, language: str | None, known: Callable[[str], bool]
) -> Route:
    auto = language == "auto"
    wanted = None if language in (None, "") or auto else language
    entry = _named(pinned, model, known) if model else _covering(pinned, wanted, auto)
    return Route(entry.id, _language(entry, wanted, auto))


def _named(pinned: Sequence[ModelEntry], model_id: str, known: Callable[[str], bool]) -> ModelEntry:
    for entry in pinned:
        if entry.id == model_id:
            return entry
    details = {"pinned": [e.id for e in pinned]}
    if known(model_id):
        raise ApiError(409, ErrorCode.MODEL_NOT_LOADED, "The model is not pinned on this worker.", details=details)
    raise ApiError(422, ErrorCode.MODEL_UNAVAILABLE, "No such model for recognize.", details=details)


def _covering(pinned: Sequence[ModelEntry], language: str | None, auto: bool) -> ModelEntry:
    if language is None:
        detecting = [e for e in pinned if e.detects_language] if auto else []
        return (detecting or pinned)[0]
    for entry in pinned:
        if entry.covers(language):
            return entry
    supported = sorted({code for e in pinned for code in e.languages})
    raise ApiError(
        422, ErrorCode.UNSUPPORTED_LANGUAGE, "No pinned model covers the language.", details={"supported": supported}
    )


def _language(entry: ModelEntry, wanted: str | None, auto: bool) -> str | None:
    if wanted is not None:
        if entry.covers(wanted):
            return wanted
        raise ApiError(
            422,
            ErrorCode.UNSUPPORTED_LANGUAGE,
            "The model does not cover the language.",
            details={"supported": list(entry.languages)},
        )
    if entry.detects_language:
        return None
    if len(entry.languages) == 1:
        return entry.languages[0]
    raise invalid_params(
        [
            FieldError(
                location="query",
                field="language",
                code=FieldCode.INVALID_VALUE if auto else FieldCode.MISSING,
                message="This model needs a language: one of the languages it covers.",
            )
        ]
    )
