"""Cutting words out of a text: what stays is as it was written, in every script."""

from __future__ import annotations

import pytest

from specivo_speech.transcript.word_cut import locate


def _cut(text: str, words: str, removed: set[int]) -> str:
    """``words``: separated by ``|``."""
    located = locate(text, words.split("|"))
    assert located is not None
    return located.without(removed)[0]


@pytest.mark.parametrize(
    ("text", "words", "removed", "left"),
    [
        # punctuation inside the words, as the recognisers give it
        ("Call John, please.", "Call|John,|please.", {1}, "Call please."),
        ("Call me, John.", "Call|me,|John.", {2}, "Call me,"),
        ("John, call me.", "John,|call|me.", {0}, "call me."),
        # punctuation between the words goes with the word it belongs to
        ("Call John, please.", "Call|John|please", {1}, "Call please."),
        ("Call me, John.", "Call|me|John", {2}, "Call me,"),
        ('He said "John" twice.', "He|said|John|twice", {2}, "He said twice."),
        ('He said "John Smith" twice.', "He|said|John|Smith|twice", {2, 3}, "He said twice."),
        ("Ask (John) now", "Ask|John|now", {1}, "Ask now"),
        ("The boys' car", "The|boys|car", {2}, "The boys'"),
        # marks that stand alone or join two words
        ("Anna – John – Mary", "Anna|John|Mary", {1}, "Anna Mary"),
        ("a well-known man", "a|well|known|man", {2}, "a well man"),
        ("one-two-three", "one|two|three", {1}, "one-three"),
        ("and/or not", "and|or|not", {0}, "or not"),
        # punctuation timed as a word of its own, and a piece of a word
        ("Hi , John , bye", "Hi|,|John|,|bye", {2}, "Hi , bye"),
        ("John's here", "John|'s|here", {0}, "here"),
        # repeated words: the one in the range goes, not another
        ("the code the code", "the|code|the|code", {1}, "the the code"),
        ("no no no", "no|no|no", {0, 2}, "no"),
        # scripts without spaces stay without them
        ("我叫王小明，住在上海。", "我|叫|王小明|住|在|上海", {2}, "我叫住在上海。"),
        ("密码是一二三。", "密码|是|一二三", {2}, "密码是"),
        ("私の名前は田中です。", "私|の|名前|は|田中|です。", {4}, "私の名前はです。"),
        ("「田中」です", "田中|です", {0}, "です"),
        ("ผมชื่อสมชายครับ", "ผม|ชื่อ|สมชาย|ครับ", {2}, "ผมชื่อครับ"),
        ("รหัสคือ 1234 นะครับ", "รหัส|คือ|1234|นะครับ", {2}, "รหัสคือ นะครับ"),
        ("สวัสดี สมชาย", "สวัสดี|สมชาย", {1}, "สวัสดี"),
        ("我叫John Smith吗", "我|叫|John|Smith|吗", {2, 3}, "我叫吗"),
    ],
)
def test_the_rest_stays_as_it_was_written(text: str, words: str, removed: set[int], left: str) -> None:
    assert _cut(text, words, removed) == left


def test_nothing_said_is_left() -> None:
    assert _cut("Yes, John!", "Yes,|John!", {0, 1}) == ""
    assert _cut("( John )", "(|John|)", {1}) == ""


def test_nothing_removed_changes_nothing() -> None:
    located = locate('A  "b" – c.', ["A", "b", "c"])
    assert located is not None and located.without(()) == ('A  "b" – c.', [0, 1, 2])


@pytest.mark.parametrize(
    ("text", "words"),
    [
        ("Call John now", ["Call", "now"]),  # a word without a time
        ("Call John", ["John", "Call"]),  # another order
        ("Call John", ["Call", "Jon"]),
        ("Call John", ["Call", "call"]),
        ("Call John", ["Call", ""]),
        ("costs 5 €", ["costs", "5"]),  # a symbol is something said
        ("concatenate a cat", ["cat"]),
        ("ดีครับ", ["ดี"]),
    ],
)
def test_words_that_do_not_describe_the_text_are_not_guessed(text: str, words: list[str]) -> None:
    assert locate(text, words) is None


def test_only_known_invisible_characters_are_nothing_said() -> None:
    located = locate("Call\u200b \u200fJohn\u2060", ["Call", "John"])
    assert located is not None and located.without({1}) == ("Call\u200b", [0])
    tagged = "Call now" + "".join(chr(0xE0000 + ord(c)) for c in "John")  # spells a name nobody sees
    assert locate(tagged, ["Call", "now"]) is None
    assert _cut("Call " + tagged[8:], "Call|" + tagged[8:], {0}) == tagged[8:]


def test_a_long_text_takes_linear_time() -> None:
    import time

    words = ['"a"'] * 2 + ["b"] * 64_000
    began = time.monotonic()
    assert locate(" ".join(words), words) is not None
    assert time.monotonic() - began < 2
