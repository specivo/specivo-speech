"""The core chunk planner: chunks cut at pauses, never longer than the recogniser takes,
forced cuts at the quietest point; and its place in the runner after voice activity."""

from __future__ import annotations

import itertools
from pathlib import Path

import numpy as np
import pytest

from specivo_speech.pipeline.chunking import ChunkPlanner, ChunkPolicy, plan_chunks
from specivo_speech.pipeline.drivers import Route
from specivo_speech.pipeline.runner import PlannedStage, Runner
from specivo_speech.pipeline.state import PipelineState
from specivo_speech.stages.types import AdapterInfo, AudioRef, Region, StageName, VadOptions
from tests.test_stage_runner import Journal, Stop

SR = 16000


def _no_read(start_ms: int, end_ms: int) -> np.ndarray:
    raise AssertionError("no region needs a forced cut")


def _spans(chunks) -> list[tuple[int, int, bool]]:
    return [(c.start_ms, c.end_ms, c.forced_cut) for c in chunks]


def test_regions_join_into_chunks_cut_at_pauses() -> None:
    regions = [Region(0, 8_000), Region(9_000, 20_000), Region(21_000, 29_000), Region(31_000, 40_000)]
    chunks = plan_chunks(regions, 60_000, ChunkPolicy(max_chunk_ms=30_000, language="th"), _no_read)
    assert _spans(chunks) == [(0, 29_000, False), (31_000, 40_000, False)]
    assert [c.index for c in chunks] == [0, 1] and {c.language for c in chunks} == {"th"}


def test_regions_are_clamped_sorted_and_merged() -> None:
    regions = [Region(5_000, 7_000), Region(-200, 1_000), Region(800, 2_000), Region(9_500, 12_000), Region(3, 3)]
    chunks = plan_chunks(regions, 10_000, ChunkPolicy(max_chunk_ms=4_000), _no_read)
    assert _spans(chunks) == [(0, 2_000, False), (5_000, 7_000, False), (9_500, 10_000, False)]
    assert chunks[0].language is None


def test_no_speech_gives_no_chunks() -> None:
    assert plan_chunks([], 10_000, ChunkPolicy(max_chunk_ms=30_000), _no_read) == ()


def test_a_long_region_is_cut_at_its_quietest_points() -> None:
    """70 s of loud sound with quiet dips 23 s and 47 s in: cut there, flagged forced."""
    pcm = np.full(70 * SR, 0.5, dtype="float32")
    for dip in (23, 47):
        pcm[dip * SR - 800 : dip * SR + 800] = 0.0
    reads: list[tuple[int, int]] = []

    def read(start_ms: int, end_ms: int) -> np.ndarray:
        reads.append((start_ms, end_ms))
        return pcm[(start_ms - 10_000) * 16 : (end_ms - 10_000) * 16]

    regions = [Region(10_000, 80_000), Region(81_000, 85_000)]
    chunks = plan_chunks(regions, 90_000, ChunkPolicy(max_chunk_ms=30_000), read)
    assert reads == [(10_000, 80_000)]
    spans = _spans(chunks)
    assert [forced for _, _, forced in spans] == [True, True, False]
    assert abs(spans[0][1] - 33_000) <= 100 and abs(spans[1][1] - 57_000) <= 100
    assert spans[2] == (spans[1][1], 85_000, False), "the last piece joins the next region"
    assert all(e - s <= 30_000 for s, e, _ in spans)


def test_policy_needs_a_real_limit() -> None:
    with pytest.raises(ValueError):
        ChunkPolicy(max_chunk_ms=10)


class Vad:
    def __init__(self) -> None:
        self.calls = 0

    def info(self) -> AdapterInfo:
        return AdapterInfo(name="fake-vad", library="fake")

    def detect(self, audio, options, *, ctx):
        self.calls += 1
        return [Region(1_000, 4_000), Region(6_000, 9_000)]


def _vad_plan(vad: Vad, max_chunk_ms: int) -> list[PlannedStage]:
    planner = ChunkPlanner(ChunkPolicy(max_chunk_ms=max_chunk_ms, language="en"), _no_read)
    return [PlannedStage(StageName.VAD, routes=(Route(vad, model_id="vad"),), options=VadOptions(), then=planner)]


def test_the_runner_plans_chunks_after_voice_activity_also_when_restored(tmp_path: Path) -> None:
    audio = AudioRef(path=tmp_path / "a.flac", duration_ms=10_000)
    journal, vad = Journal(), Vad()
    runner = Runner(job_id="j", journal=journal, stop=Stop(), scratch_dir=tmp_path)
    state = runner.run(_vad_plan(vad, 5_000), PipelineState(audio=audio, chunks=())).state
    assert [(c.start_ms, c.end_ms) for c in state.chunks] == [(1_000, 4_000), (6_000, 9_000)]

    again = Journal(earlier={r.stage: r for r in journal.last}, checkpoints=journal.checkpoints)
    runner = Runner(job_id="j", journal=again, stop=Stop(), scratch_dir=tmp_path)
    restored = runner.run(_vad_plan(vad, 5_000), PipelineState(audio=audio, chunks=())).state
    assert vad.calls == 1 and restored.chunks == state.chunks

    # Another chunk policy is another key: the stage runs again.
    other = Journal(earlier={r.stage: r for r in journal.last}, checkpoints=journal.checkpoints)
    runner = Runner(job_id="j", journal=other, stop=Stop(), scratch_dir=tmp_path)
    joined = runner.run(_vad_plan(vad, 30_000), PipelineState(audio=audio, chunks=())).state
    assert vad.calls == 2 and [(c.start_ms, c.end_ms) for c in joined.chunks] == [(1_000, 9_000)]


def test_the_planner_key_does_not_name_the_reader() -> None:
    a = ChunkPlanner(ChunkPolicy(30_000), _no_read)
    b = ChunkPlanner(ChunkPolicy(30_000), lambda s, e: np.zeros(1))
    assert repr(a) == repr(b)


def test_no_chunk_is_longer_than_the_limit_even_when_the_samples_are_short() -> None:
    """The file holds less audio than the probe said: the rest is cut evenly."""
    regions = [Region(0, 95_000)]
    chunks = plan_chunks(regions, 100_000, ChunkPolicy(max_chunk_ms=30_000), lambda s, e: np.zeros(16_000, "float32"))
    assert all(c.end_ms - c.start_ms <= 30_000 for c in chunks)
    assert (chunks[0].start_ms, chunks[-1].end_ms) == (0, 95_000)
    assert [c.forced_cut for c in chunks][:-1] == [True] * (len(chunks) - 1) and not chunks[-1].forced_cut


@pytest.mark.parametrize("seed", range(20))
def test_random_regions_give_ordered_chunks_within_the_limit(seed: int) -> None:
    rng = np.random.default_rng(seed)
    duration = int(rng.integers(10_000, 400_000))
    starts = np.sort(rng.integers(0, duration, size=int(rng.integers(1, 30))))
    regions = [Region(int(s), int(s + rng.integers(100, 90_000))) for s in starts]
    noise = rng.uniform(-0.5, 0.5, size=duration * 16).astype("float32")
    chunks = plan_chunks(regions, duration, ChunkPolicy(max_chunk_ms=30_000), lambda s, e: noise[s * 16 : e * 16])
    assert all(0 < c.end_ms - c.start_ms <= 30_000 for c in chunks)
    assert all(a.end_ms <= b.start_ms for a, b in itertools.pairwise(chunks))
    assert [c.index for c in chunks] == list(range(len(chunks)))
    assert all(0 <= c.start_ms and c.end_ms <= duration for c in chunks)
