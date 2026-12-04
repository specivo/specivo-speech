"""UUID version 7 ids made in the application."""

from __future__ import annotations

import threading
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from specivo_speech.core import ids


def test_version_variant_and_time() -> None:
    before = datetime.now(UTC)
    value = ids.new_id()
    assert value.version == 7 and value.variant == uuid.RFC_4122
    assert before - timedelta(milliseconds=2) <= ids.id_time(value) <= datetime.now(UTC)


def test_ids_of_one_process_strictly_increase_within_a_millisecond() -> None:
    made = [ids.new_id() for _ in range(5000)]
    assert made == sorted(made) and len(set(made)) == len(made)


def test_a_full_counter_borrows_the_next_millisecond(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ids.time, "time_ns", lambda: 1_700_000_000_000 * 1_000_000)
    made = [ids.new_id() for _ in range(5000)]
    assert made == sorted(made) and len(set(made)) == 5000


def test_a_clock_step_back_keeps_the_order(monkeypatch: pytest.MonkeyPatch) -> None:
    first = ids.new_id()
    monkeypatch.setattr(ids.time, "time_ns", lambda: 0)
    assert ids.new_id() > first


def test_threads_never_make_the_same_id() -> None:
    made: list[uuid.UUID] = []
    lock = threading.Lock()

    def work() -> None:
        mine = [ids.new_id() for _ in range(2000)]
        with lock:
            made.extend(mine)

    threads = [threading.Thread(target=work) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(set(made)) == 16000


def test_id_time_refuses_other_versions() -> None:
    with pytest.raises(ValueError):
        ids.id_time(uuid.uuid4())
