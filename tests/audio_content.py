"""What a file holds, by frequency: synthetic two-channel recordings with known tones, and the
measures the media tests take of an output with ffmpeg's own decode, not the service's."""

from __future__ import annotations

import math
import subprocess
from pathlib import Path

import numpy as np

RATE = 48_000
LEFT_HZ, RIGHT_HZ = 500, 1700  # each channel's own tone
SECRET_HZ = 2900  # what an edit removes
ONSET_MS = 4700  # 300 ms of silence end here


def _tone(hertz: int, length: int) -> np.ndarray:
    return np.sin(2 * np.pi * hertz / RATE * np.arange(length))


def write(target: Path, audio: np.ndarray) -> Path:
    """``audio`` (frames by channels, -1 to 1) as a 16-bit WAV at 48 kHz."""
    raw = np.rint(audio * 32767).astype("<i2").tobytes()
    subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-y", "-f", "s16le", "-ar", str(RATE), "-ac", str(audio.shape[1]),
         "-i", "-", "-c:a", "pcm_s16le", "-f", "wav", str(target)],
        input=raw, check=True,
    )  # fmt: skip
    return target


def recording(
    channels: tuple[int, ...] = (LEFT_HZ, RIGHT_HZ), secrets: tuple[tuple[int, int, int], ...] = ()
) -> np.ndarray:
    """Six seconds: each channel its own tone, silent from ``ONSET_MS`` - 300 to ``ONSET_MS``.
    ``secrets``: ``(channel, start_ms, end_ms)`` where ``SECRET_HZ`` sounds on top."""
    audio = np.stack([0.3 * _tone(hertz, 6 * RATE) for hertz in channels], axis=1)
    for channel, start, end in secrets:
        first, last = start * RATE // 1000, end * RATE // 1000
        audio[first:last, channel] += 0.3 * _tone(SECRET_HZ, last - first)
    audio[(ONSET_MS - 300) * RATE // 1000 : ONSET_MS * RATE // 1000] = 0
    return audio


def unaligned(count: int, length_ms: int, gap_ms: int = 700) -> tuple[np.ndarray, list[tuple[int, int]]]:
    """``count`` ranges that start and end all over the frame of every codec, and a loud mono
    recording for them: like speech (a gliding pitch, syllables), a square wave and a sine in turn,
    up to -1 dBFS. A codec spreads each of them differently."""
    steps = np.random.default_rng(1).integers(0, 97, count)  # ms; a frame lasts 20 to 72
    starts = 500 + np.cumsum(steps + length_ms + gap_ms) - length_ms
    ranges = [(int(start), int(start) + length_ms) for start in starts]
    length = (ranges[-1][1] + 500) * RATE // 1000
    at = np.arange(length) / RATE
    turns = 2 * np.pi * np.cumsum(130 + 35 * np.sin(2 * np.pi * 0.3 * at)) / RATE
    voice = sum(np.sin(h * turns) / (1 + ((h * 130 - 600) / 350) ** 2) for h in range(1, 25))
    voice = voice / np.abs(voice).max() * (0.25 + 0.75 * np.clip(np.sin(2 * np.pi * 3.7 * at), 0, 1))
    sounds = (voice, np.sign(_tone(313, length)), _tone(440, length))
    audio = np.zeros(length)
    edges = [0, *(end + gap_ms // 2 for _, end in ranges[:-1]), length]
    for i, (first, last) in enumerate(zip(edges, edges[1:], strict=False)):  # changes between two ranges
        part = slice(first * RATE // 1000 if i else 0, length if last == length else last * RATE // 1000)
        audio[part] = sounds[i % 3][part]
    return 0.89 * audio[:, None], ranges


def _stream(file: Path, entry: str) -> int:
    command = ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", f"stream={entry}", "-of", "csv=p=0"]
    found = subprocess.run([*command, str(file)], capture_output=True, text=True, check=True).stdout
    return int(found.strip().rstrip(","))


def decode(file: Path, rate: int = RATE) -> np.ndarray:
    """Every channel of ``file`` at ``rate``, frames by channels."""
    pcm = subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-i", str(file), "-ar", str(rate), "-f", "f32le", "-"],
        capture_output=True, check=True,
    )  # fmt: skip
    return np.frombuffer(pcm.stdout, dtype="<f4").reshape(-1, _stream(file, "channels"))


def level(audio: np.ndarray, hertz: int, start_ms: int, end_ms: int) -> float:
    """The level of the tone of ``hertz`` in a stretch of one channel, in dB of full scale."""
    part = audio[start_ms * RATE // 1000 : end_ms * RATE // 1000] * np.hanning((end_ms - start_ms) * RATE // 1000)
    turn = np.exp(-2j * np.pi * hertz / RATE * np.arange(len(part)))
    return 20 * math.log10(max(4 * abs(np.dot(part, turn)) / len(part), 1e-9))


def peak(file: Path, start_ms: int, end_ms: int) -> float:
    """The loudest sample of a stretch, over every channel, in dBFS: at the file's own rate, as a
    resampler spreads the sound next to the stretch into it."""
    rate = _stream(file, "sample_rate")
    part = decode(file, rate)[-(-start_ms * rate // 1000) : end_ms * rate // 1000]
    return 20 * math.log10(max(float(np.abs(part).max()), 1e-9))


def onset_ms(audio: np.ndarray, after_ms: int) -> float:
    """Where the first sound after ``after_ms`` starts."""
    first = after_ms * RATE // 1000
    loud = np.flatnonzero(np.abs(audio[first:]).max(axis=1) > 0.05)
    return (first + int(loud[0])) * 1000 / RATE
