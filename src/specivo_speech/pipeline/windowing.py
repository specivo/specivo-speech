"""Split audio longer than one model call into windows cut at pauses.

Used by the chunk planner (``pipeline.chunking``) for a stretch of speech longer than the
recogniser's chunk limit with no pause in it, and by the realtime path for a phrase
longer than one model window. The audio is cut into windows of at most
``window_secs`` and of about equal length; each cut goes to the quietest point near its
aim, so it falls into a pause between words rather than through one. No voice-activity
model: plain frame energy, smoothed over a short span so a stop consonant inside a word
does not look like a pause.

Pure numpy, no model: tested on synthetic audio.
"""

from __future__ import annotations

import itertools
import math

import numpy as np

SAMPLE_RATE = 16000
# Energy frames: 25 ms long, every 10 ms; smoothed over 15 frames (about 0.17 s).
_FRAME = 400
_HOP = 160
_SMOOTH_FRAMES = 15
# Windows are planned this much shorter than the maximum on average, so a cut can move
# to a pause on either side of its aim.
SLACK_SECS = 2.0


def frame_energy(pcm: np.ndarray) -> np.ndarray:
    """Mean square of 25 ms frames every 10 ms, smoothed. One value per hop."""
    n = len(pcm)
    if n < _FRAME:
        return np.array([float(np.mean(np.square(pcm, dtype=np.float64)))] if n else [])
    sq = np.square(pcm, dtype=np.float64)
    csum = np.concatenate(([0.0], np.cumsum(sq)))
    starts = np.arange(0, n - _FRAME + 1, _HOP)
    energy = (csum[starts + _FRAME] - csum[starts]) / _FRAME
    kernel = np.ones(_SMOOTH_FRAMES) / _SMOOTH_FRAMES
    return np.convolve(energy, kernel, mode="same")


def cut_points(pcm: np.ndarray, window_secs: float, search_secs: float, sample_rate: int = SAMPLE_RATE) -> list[int]:
    """Sample offsets where the audio is cut; empty when it fits in one window.

    The audio gets as many windows as needed for each to be at most
    ``window_secs - SLACK_SECS`` on average, so every cut has room to move. Each cut
    aims at an equal share of what is left and goes to the quietest frame within
    ``search_secs / 2`` of that aim, never making a window longer than ``window_secs``
    and never leaving more than the remaining windows can hold.
    """
    n = len(pcm)
    window = int(window_secs * sample_rate)
    if n <= window:
        return []
    count = math.ceil(n / max(window - int(SLACK_SECS * sample_rate), window // 2))
    half = int(search_secs * sample_rate / 2)
    energy = frame_energy(pcm)
    cuts: list[int] = []
    start = 0
    for left in range(count, 1, -1):  # windows still to place, this one included
        aim = start + (n - start) // left
        lo = max(aim - half, n - (left - 1) * window, start + _FRAME)
        hi = min(aim + half, start + window)
        lo_i, hi_i = lo // _HOP, max(lo // _HOP, (hi - _FRAME) // _HOP)
        region = energy[lo_i : hi_i + 1]
        # the quietest frame; among equally quiet ones the one nearest the aim
        dist = np.abs(np.arange(lo_i, lo_i + len(region)) * _HOP + _FRAME // 2 - aim)
        idx = lo_i + int(np.lexsort((dist, region))[0])
        cut = min(max(idx * _HOP + _FRAME // 2, lo), hi)
        cuts.append(cut)
        start = cut
    return cuts


def split(
    pcm: np.ndarray, window_secs: float, search_secs: float, sample_rate: int = SAMPLE_RATE
) -> list[tuple[int, np.ndarray]]:
    """``[(offset_samples, chunk)]`` covering the whole input without gaps or overlap."""
    bounds = [0, *cut_points(pcm, window_secs, search_secs, sample_rate), len(pcm)]
    return [(a, pcm[a:b]) for a, b in itertools.pairwise(bounds) if b > a]
