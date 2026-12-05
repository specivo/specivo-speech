"""Checks of the media tools' sandbox and ffmpeg (processes that run them)."""

from __future__ import annotations

import sys

from specivo_speech.doctor import Result, failed, passed, skipped, warned

MIN_FFMPEG = (7, 1)
_LINUX = sys.platform.startswith("linux")


def sandbox_mode(mode: str) -> Result:
    if mode == "required":
        return passed("sandbox_mode", "MEDIA_SANDBOX=required")
    if mode == "best_effort":
        return warned("sandbox_mode", "MEDIA_SANDBOX=best_effort: tools may run without a protection")
    return failed("sandbox_mode", f"MEDIA_SANDBOX={mode}: media tools run without a sandbox")


def landlock(mode: str, abi: int | None = None) -> Result:
    from specivo_speech.media import launcher, sandbox

    if not _LINUX:
        return skipped("landlock", "not Linux", strict=True)
    abi = launcher.landlock_abi() if abi is None else abi
    gaps = sandbox.missing(abi)
    if abi < sandbox.MIN_REQUIRED_ABI:
        result = failed if mode == "required" else warned
        return result("landlock", f"Landlock ABI {abi}: missing {'; '.join(gaps)}")
    if gaps:
        return warned("landlock", f"Landlock ABI {abi}: missing {'; '.join(gaps)}")
    return passed("landlock", f"Landlock ABI {abi}")


def seccomp_filter(mode: str) -> Result:
    from specivo_speech.media import sandbox

    if not _LINUX:
        return skipped("seccomp_filter", "not Linux", strict=True)
    report = sandbox.self_test()
    if report.ok:
        return passed("seccomp_filter", report.detail)
    return (failed if mode == "required" else warned)("seccomp_filter", report.detail)


def ffmpeg_version() -> Result:
    from specivo_speech.media import tool_version

    try:
        version = tool_version.ffmpeg_version()
    except Exception as exc:
        return failed("ffmpeg_version", f"ffmpeg -version failed: {type(exc).__name__}")
    if version is None:
        return warned("ffmpeg_version", "ffmpeg does not say its version (a development build?)")
    shown = f"{version[0]}.{version[1]}"
    if version < MIN_FFMPEG:
        return warned(
            "ffmpeg_version", f"ffmpeg {shown} is older than {MIN_FFMPEG[0]}.{MIN_FFMPEG[1]}: decoder fixes missing"
        )
    return passed("ffmpeg_version", f"ffmpeg {shown}")
