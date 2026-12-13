"""What ffmpeg and ffprobe may read: protocols, containers (demuxers) and decoders.

Every tool run gets these as input options (``runner``). They are fixed in code; no
request value ever changes them.

- **Protocols:** ``file`` for files in a job's scratch directory, ``pipe`` alone for
  in-memory decoding (realtime). No network protocol, so a playlist or manifest inside
  a file cannot make ffmpeg fetch anything.
- **Containers:** plain ones only. Playlist and reference formats (HLS, DASH, concat,
  image sequences, subtitle formats with includes) are not on the list; the probe also
  refuses text playlists by their first bytes (``looks_like_playlist``), whatever
  ffmpeg would detect.
- **Decoders:** audio decoders only (``-codec_whitelist``) for every run that decodes:
  the conversion, the full probe of an audio-only file, and both realtime runs. A
  video stream's frames are never decoded. The one run without the list is the first
  probe of a file (``FILE_STREAMS``: ``-nofind_stream_info``, so no frame is decoded):
  ffprobe opens a decoder for every stream it shows and stops at the first one off
  the list, so it could not even tell that a file holds video. Opening a decoder
  parses the stream's codec header (``extradata``), which is attack surface too; that
  run is under the same sandbox and limits as the rest.
"""

from __future__ import annotations

from dataclasses import dataclass

# Demuxer names as ffmpeg knows them; a demuxer with several names (``mov,mp4,m4a,...``,
# ``matroska,webm``) passes when one of them is listed.
FILE_DEMUXERS = (
    "wav",
    "mp3",
    "flac",
    "ogg",
    "matroska",
    "webm",
    "mov",
    "mp4",
    "m4a",
    "aac",
    "amr",
    "aiff",
    "caf",
    "asf",
    "avi",
    "mpegts",
)

# Containers whose timestamps are the samples: no gap, no clock, no second stream to wait for.
WITHOUT_TIMESTAMPS = frozenset({"wav", "aiff", "mp3", "flac", "aac", "amr"})

# The realtime path takes short phrases in common audio formats only.
PIPE_DEMUXERS = ("wav", "mp3", "ogg", "flac")

# Decoder names (``ffmpeg -decoders``): speech and music codecs found in the containers above.
AUDIO_DECODERS = (
    "aac",
    "aac_fixed",
    "aac_latm",
    "ac3",
    "ac3_fixed",
    "eac3",
    "alac",
    "amrnb",
    "amrwb",
    "flac",
    "mp1",
    "mp1float",
    "mp2",
    "mp2float",
    "mp3",
    "mp3float",
    "opus",
    "libopus",
    "vorbis",
    "wmav1",
    "wmav2",
    "wmapro",
    "wmalossless",
    "gsm",
    "gsm_ms",
    "g722",
    "g726",
    "g726le",
    "adpcm_ima_wav",
    "adpcm_ima_qt",
    "adpcm_ms",
    "pcm_alaw",
    "pcm_mulaw",
    "pcm_u8",
    "pcm_s8",
    "pcm_s16le",
    "pcm_s16be",
    "pcm_s24le",
    "pcm_s24be",
    "pcm_s32le",
    "pcm_s32be",
    "pcm_f32le",
    "pcm_f32be",
    "pcm_f64le",
    "pcm_f64be",
)


@dataclass(frozen=True)
class InputGuard:
    """The input options of one tool run."""

    protocols: tuple[str, ...]
    demuxers: tuple[str, ...]
    # None: no decoder list (only ``FILE_STREAMS``, which decodes no frame).
    decoders: tuple[str, ...] | None

    def options(self) -> list[str]:
        opts = ["-protocol_whitelist", ",".join(self.protocols), "-format_whitelist", ",".join(self.demuxers)]
        if self.decoders is not None:
            opts += ["-codec_whitelist", ",".join(self.decoders)]
        return opts


# The first probe of a file: stream types and count from the headers, no frame decoded.
FILE_STREAMS = InputGuard(protocols=("file",), demuxers=FILE_DEMUXERS, decoders=None)
# The full probe of an audio-only file, and the conversion.
FILE_PROBE = InputGuard(protocols=("file",), demuxers=FILE_DEMUXERS, decoders=AUDIO_DECODERS)
FILE_DECODE = FILE_PROBE
# Realtime: a video stream makes the probe fail, which refuses the input.
PIPE_PROBE = InputGuard(protocols=("pipe",), demuxers=PIPE_DEMUXERS, decoders=AUDIO_DECODERS)
PIPE_DECODE = InputGuard(protocols=("pipe",), demuxers=PIPE_DEMUXERS, decoders=AUDIO_DECODERS)

# Text playlists and manifests, by their first bytes (after a byte order mark and
# white space): HLS, the concat demuxer's script, PLS, and XML (DASH, SMIL, ...).
_PLAYLIST_STARTS = (b"#EXTM3U", b"#EXT-X-", b"ffconcat", b"[playlist]", b"<?xml", b"<mpd", b"<smil", b"file ")


def looks_like_playlist(head: bytes) -> bool:
    """The file begins like a playlist or a manifest (refused before any tool runs)."""
    text = head.removeprefix(b"\xef\xbb\xbf").lstrip().lower()
    return any(text.startswith(start.lower()) for start in _PLAYLIST_STARTS)


# The encode of an edit: the raw PCM the worker wrote itself (no container is parsed).
PCM_INPUT = InputGuard(protocols=("file",), demuxers=("s16le", "s32le"), decoders=("pcm_s16le", "pcm_s32le"))

# The check of an output the service wrote (added in 0.3.0): only the demuxer of the
# muxer that wrote it and the decoder of its codec. The output was written from the
# client's audio, so it is decoded under a list as narrow as its format.
_OUTPUT_DEMUXERS = {
    "webm": ("matroska", "webm"),
    "ogg": ("ogg",),
    "mp4": ("mov", "mp4", "m4a"),
    "flac": ("flac",),
    "wav": ("wav",),
    "mp3": ("mp3",),
}
_OUTPUT_DECODERS = {
    "opus": ("opus", "libopus"),
    "aac": ("aac",),
    "flac": ("flac",),
    "pcm_s16le": ("pcm_s16le",),
    # ``mp3float`` is ffmpeg's default; ``mp3`` the one of a build without it.
    "mp3": ("mp3float", "mp3"),
}


def output_guard(muxer: str, codec: str) -> InputGuard:
    """The input guard of a check of an output written by ``muxer`` in ``codec``
    (``KeyError`` for a format the service does not write)."""
    return InputGuard(protocols=("file",), demuxers=_OUTPUT_DEMUXERS[muxer], decoders=_OUTPUT_DECODERS[codec])
