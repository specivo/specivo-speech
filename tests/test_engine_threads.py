"""The torch thread limit applies to the whole process before models load."""

from __future__ import annotations

import pytest

from specivo_speech.engines.threads import apply_torch_threads

torch = pytest.importorskip("torch")


@pytest.fixture
def keep_threads():
    before = torch.get_num_threads()
    yield
    torch.set_num_threads(before)


@pytest.mark.parametrize("unset", [None, 0, -1])
def test_unset_or_zero_leaves_torchs_default(unset: int | None, keep_threads: None) -> None:
    before = torch.get_num_threads()
    assert apply_torch_threads(unset) is None
    assert torch.get_num_threads() == before


def test_a_limit_applies_to_torch_for_every_engine(keep_threads: None) -> None:
    assert apply_torch_threads(1) == 1
    assert torch.get_num_threads() == 1
