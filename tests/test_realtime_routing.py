"""Which pinned model serves a recognize request, and in which language (``realtime.routing``)."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from specivo_speech.api.v1.errors import ApiError
from specivo_speech.realtime.routing import Route, choose
from specivo_speech.realtime.service import Recognition, join_recognitions
from specivo_speech.registry.catalogue import primary


@dataclass(frozen=True)
class Entry:
    id: str
    languages: tuple[str, ...]
    detects_language: bool = False

    def covers(self, language: str) -> bool:
        return language in self.languages or primary(language) in self.languages


RU = Entry("ru-only", ("ru",))
MULTI = Entry("multi", ("en", "th", "pt"), detects_language=True)
PAIR = Entry("pair", ("en", "th"))  # several languages, no detection
KNOWN = {"ru-only", "multi", "pair", "other-recognizer"}


def _choose(pinned, model=None, language=None) -> Route:
    return choose(pinned, model, language, KNOWN.__contains__)


def _refused(pinned, model=None, language=None) -> ApiError:
    with pytest.raises(ApiError) as info:
        _choose(pinned, model, language)
    return info.value


@pytest.mark.parametrize(
    "pinned,model,language,expected",
    [
        ([RU, MULTI], None, None, Route("ru-only", "ru")),  # the first pinned model, its only language
        ([RU, MULTI], None, "", Route("ru-only", "ru")),
        ([RU, MULTI], None, "th", Route("multi", "th")),  # the first that covers the language
        ([RU, MULTI], None, "pt-BR", Route("multi", "pt-BR")),  # primary subtag, regional code kept
        ([RU, MULTI], None, "auto", Route("multi", None)),  # auto: the first that detects
        ([RU], None, "auto", Route("ru-only", "ru")),  # no detecting model: the first
        ([RU, MULTI], "multi", None, Route("multi", None)),  # detects
        ([RU, MULTI], "ru-only", "auto", Route("ru-only", "ru")),
        ([PAIR], None, "en", Route("pair", "en")),
    ],
)
def test_routes(pinned, model, language, expected):
    assert _choose(pinned, model, language) == expected


def test_a_known_model_not_pinned_and_an_unknown_one():
    error = _refused([RU, MULTI], "other-recognizer")
    assert (error.status, error.code, error.details) == (409, "model_not_loaded", {"pinned": ["ru-only", "multi"]})
    error = _refused([RU, MULTI], "nope")
    assert (error.status, error.code, error.details) == (422, "model_unavailable", {"pinned": ["ru-only", "multi"]})
    assert "nope" not in error.message


def test_a_language_not_covered():
    error = _refused([RU, MULTI], language="sw")
    assert (error.status, error.code, error.details) == (
        422,
        "unsupported_language",
        {"supported": ["en", "pt", "ru", "th"]},
    )
    error = _refused([RU, MULTI], "ru-only", "en-GB")
    assert (error.status, error.code, error.details) == (422, "unsupported_language", {"supported": ["ru"]})
    assert "en-GB" not in error.message


@pytest.mark.parametrize("language,code", [(None, "missing"), ("auto", "invalid_value")])
def test_a_model_of_several_languages_without_detection_needs_one(language, code):
    error = _refused([PAIR], language=language)
    assert (error.status, error.code) == (422, "invalid_params")
    assert error.fields is not None
    assert [(f.location, f.field, f.code) for f in error.fields] == [("query", "language", code)]


def test_joined_windows_keep_text_raw_none_when_a_model_has_no_plain_form():
    parts = [(0.0, Recognition("One.", None, language="th")), (20.0, Recognition("Two.", None, language="th"))]
    joined = join_recognitions(parts)
    assert joined.text == "One. Two." and joined.text_raw is None and joined.language == "th"
    mixed = join_recognitions([(0.0, Recognition("One.", "one")), (20.0, Recognition("Two.", None))])
    assert mixed.text_raw is None
