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
- **Decoders:** audio decoders only, for the conversion. A video stream is never
  decoded: every command maps one audio stream and drops video, subtitles and data.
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
    # None: no decoder list. ffprobe stops at the first stream whose decoder is not on
    # the list (a video stream), so the probe goes without it; it decodes only a few
    # frames within its probe size, and the conversion has the list.
    decoders: tuple[str, ...] | None

    def options(self) -> list[str]:
        opts = ["-protocol_whitelist", ",".join(self.protocols), "-format_whitelist", ",".join(self.demuxers)]
        if self.decoders is not None:
            opts += ["-codec_whitelist", ",".join(self.decoders)]
        return opts


FILE_PROBE = InputGuard(protocols=("file",), demuxers=FILE_DEMUXERS, decoders=None)
FILE_DECODE = InputGuard(protocols=("file",), demuxers=FILE_DEMUXERS, decoders=AUDIO_DECODERS)
PIPE_PROBE = InputGuard(protocols=("pipe",), demuxers=PIPE_DEMUXERS, decoders=None)
PIPE_DECODE = InputGuard(protocols=("pipe",), demuxers=PIPE_DEMUXERS, decoders=AUDIO_DECODERS)

# Text playlists and manifests, by their first bytes (after a byte order mark and
# white space): HLS, the concat demuxer's script, PLS, and XML (DASH, SMIL, ...).
_PLAYLIST_STARTS = (b"#EXTM3U", b"#EXT-X-", b"ffconcat", b"[playlist]", b"<?xml", b"<mpd", b"<smil", b"file ")


def looks_like_playlist(head: bytes) -> bool:
    """The file begins like a playlist or a manifest (refused before any tool runs)."""
    text = head.removeprefix(b"\xef\xbb\xbf").lstrip().lower()
    return any(text.startswith(start.lower()) for start in _PLAYLIST_STARTS)
