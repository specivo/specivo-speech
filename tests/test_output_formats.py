"""Custom output formats: the table, what a request may say, sizes, availability, and the routes.
No ffmpeg here but in the last test (``test_media_formats`` has the sound)."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient

from specivo_speech.core import conversions, edits, output_formats
from specivo_speech.core.conversions import TAKES_OUTPUTS, Availability
from specivo_speech.core.output_formats import CODECS, Codec, CustomFormat, FormatContainer
from specivo_speech.core.output_sizes import Source, conversion_bytes, edit_bytes
from specivo_speech.media.formats import output_guard
from specivo_speech.media.outputs import encoder_args, targets
from specivo_speech.media.probe import AudioStream
from tests import helpers, media_samples
from tests.conftest import auth_headers
from tests.test_conversions import _worker
from tests.v1 import error, upload

HOUR_MS = 3_600_000
RANGE = {"start_ms": 0, "end_ms": 900}


def _problems(parse, given: dict[str, Any]) -> list[tuple[str, str]]:
    with pytest.raises((conversions.InvalidOptions, edits.InvalidEdit)) as caught:
        parse(given)
    return list(caught.value.problems)


def _every() -> list[CustomFormat]:
    return [
        CustomFormat(codec, container, rate, kbps)
        for codec, spec in CODECS.items()
        for container in spec.containers
        for rate, allowed in spec.rates.items()
        for kbps in allowed.bitrates_kbps or (None,)
    ]


# -- the table -----------------------------------------------------------------------------------


def test_every_default_is_in_the_table_for_one_channel_and_two() -> None:
    for codec, spec in CODECS.items():
        assert (spec.default_rate is None) == (spec.kbps_per_channel is None)
        for allowed in spec.rates.values():
            if spec.kbps_per_channel is not None:
                assert {spec.kbps_per_channel, 2 * spec.kbps_per_channel} <= set(allowed.bitrates_kbps), codec
                assert allowed.guard_ms > 0
            else:
                assert (allowed.bitrates_kbps, allowed.guard_ms) == ((), 0)


def test_the_bit_rates_are_what_the_codecs_have() -> None:
    for rate, allowed in CODECS[Codec.AAC].rates.items():
        assert max(allowed.bitrates_kbps) * 1000 <= 6 * rate  # of one channel
    mpeg = {16000: 160, 22050: 160, 24000: 160, 32000: 320, 44100: 320, 48000: 320}
    assert {rate: max(a.bitrates_kbps) for rate, a in CODECS[Codec.MP3].rates.items()} == mpeg


def test_nothing_of_a_request_reaches_a_command_but_the_tables_values() -> None:
    stream = AudioStream(index=0, codec="pcm_s16le", sample_rate=48000, channels=2, duration_ms=1000)
    for fmt in _every():
        given = {"format": fmt.to_json(), "channels": "keep"}
        (target,) = targets(conversions.parse(given), stream)
        args = encoder_args(target.format)
        assert args[args.index("-ar") + 1] == str(fmt.sample_rate) and args[args.index("-ac") + 1] == "2"
        assert args[args.index("-c:a") + 1] == fmt.encoder in conversions.ENCODERS
        assert args[args.index("-f") + 1] == fmt.muxer in conversions.MUXERS
        assert ("-b:a" in args) is (fmt.bitrate_kbps is not None)
        guard = output_guard(target.format.muxer, target.format.codec)
        assert guard.demuxers and guard.decoders
        # Only the M4A muxer reads its output back: the sandbox grants no other format more than a preset has.
        assert target.format.rereads_output is (fmt.container == FormatContainer.M4A)


# -- what a request may say ------------------------------------------------------------------------


def test_defaults_are_filled_in() -> None:
    chosen = conversions.parse({"format": {"codec": "mp3"}})
    assert chosen.format == CustomFormat(Codec.MP3, FormatContainer.MP3, 44100, None)
    assert (chosen.preset, chosen.channels, chosen.container) == (None, "mono", None)
    stored = chosen.to_json()
    assert stored["preset"] == "custom"
    assert stored["format"] == {"container": "mp3", "codec": "mp3", "bitrate_kbps": None, "sample_rate": 44100}
    assert conversions.parse(stored) == chosen
    edit = edits.parse({"operations": [RANGE], "output": {"format": {"codec": "opus"}, "channels": "split"}})
    assert edits.parse(edit.to_json()) == edit and edit.to_json()["output"]["preset"] == "custom"
    assert "format" not in conversions.parse({"preset": "playback"}).to_json()


@pytest.mark.parametrize(
    ("fmt", "field", "allowed"),
    [
        ({}, "format.codec", "opus, aac, mp3, flac, pcm_s16le"),
        ({"codec": "vorbis"}, "format.codec", "opus, aac, mp3, flac, pcm_s16le"),
        ({"codec": "opus", "container": "m4a"}, "format.container", "webm, ogg"),
        ({"codec": "flac", "container": "ogg"}, "format.container", "One of flac "),
        ({"codec": "opus", "sample_rate": 44100}, "format.sample_rate", "16000, 24000, 48000"),
        ({"codec": "aac", "sample_rate": 16000}, "format.sample_rate", "22050, 24000, 32000, 44100, 48000"),
        ({"codec": "mp3", "sample_rate": True}, "format.sample_rate", "16000"),
        ({"codec": "mp3", "sample_rate": "44100; rm"}, "format.sample_rate", "16000"),
        ({"codec": "mp3", "bitrate_kbps": 100}, "format.bitrate_kbps", "48, 64, 96, 128, 160, 192, 256, 320"),
        ({"codec": "mp3", "bitrate_kbps": 192, "sample_rate": 24000}, "format.bitrate_kbps", "48, 64, 96, 128, 160 "),
        ({"codec": "flac", "bitrate_kbps": 64}, "format.bitrate_kbps", "leave it out"),
        ({"codec": "pcm_s16le", "sample_rate": 8000, "bitrate_kbps": 64}, "format.bitrate_kbps", "leave it out"),
    ],
)
def test_a_combination_outside_the_table_names_the_field_and_what_is_allowed(fmt, field: str, allowed: str) -> None:
    ((name, message),) = _problems(conversions.parse, {"format": fmt})
    assert name == field and allowed in message
    ((name, message),) = _problems(edits.parse, {"operations": [RANGE], "output": {"format": fmt}})
    assert name == f"output.{field}" and allowed in message


def test_exactly_one_of_a_preset_and_a_format() -> None:
    both = {"preset": "playback", "format": {"codec": "opus"}}
    assert [f for f, _ in _problems(conversions.parse, both)] == ["format"]
    assert [f for f, _ in _problems(conversions.parse, {})] == ["preset"]
    for preset in ("same", "playback"):
        given = {"operations": [RANGE], "output": {"preset": preset, "format": {"codec": "opus"}}}
        assert [f for f, _ in _problems(edits.parse, given)] == ["output.format"]
    outer = {"format": {"codec": "opus"}, "container": "ogg"}
    assert [f for f, _ in _problems(conversions.parse, outer)] == ["container"]
    assert [f for f, _ in _problems(edits.parse, {"operations": [RANGE], "output": outer})] == ["output.container"]


@pytest.mark.parametrize("codec", ["flac", "pcm_s16le"])
def test_speech_loudness_is_not_for_lossless_formats(codec: str) -> None:
    given = {"format": {"codec": codec}, "loudness": "speech"}
    assert [f for f, _ in _problems(conversions.parse, given)] == ["loudness"]


# -- sizes -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("channels", ["mono", "keep", "split"])
@pytest.mark.parametrize("source", [1, 2, 6])
@pytest.mark.parametrize("codec", ["pcm_s16le", "mp3", "pcm_f32le"])
def test_the_estimate_is_between_what_is_written_and_what_a_tool_may_write(
    channels: str, source: int, codec: str
) -> None:
    stream = AudioStream(0, codec, 44_100, source, HOUR_MS)
    media = {"container": "wav", "duration_ms": HOUR_MS, "audio_streams": [stream.to_json()]}
    given = Source(HOUR_MS, 10**12, media)
    for fmt in [*_every(), *(CustomFormat(c, CODECS[c].containers[0], CODECS[c].default_rate, None) for c in Codec)]:
        options = conversions.parse({"format": fmt.to_json(), "channels": channels})
        formats = [t.format for t in targets(options, stream)]
        wide = 3 if fmt.codec == Codec.FLAC and codec != "pcm_s16le" else 2
        least = sum((f.bitrate_kbps * 125 if f.bitrate_kbps else f.sample_rate * f.channels * wide) for f in formats)
        most = sum(f.max_output_bytes(3600) for f in formats)
        assert least * 3600 <= conversion_bytes(options, given) <= most, fmt
        asked = {"operations": [RANGE], "output": {"format": fmt.to_json(), "channels": channels}}
        assert edit_bytes(edits.parse(asked), given) == conversion_bytes(options, given)


def test_a_split_edit_counts_every_channel() -> None:
    media = {"duration_ms": HOUR_MS, "audio_streams": [AudioStream(0, "pcm_s16le", 48_000, 2, HOUR_MS).to_json()]}

    def size(output: dict[str, Any], source: Source) -> int:
        return edit_bytes(edits.parse({"operations": [RANGE], "output": output}), source)

    known = Source(HOUR_MS, 10**12, media)
    assert size({"preset": "archive", "channels": "split"}, known) == pytest.approx(691.2e6, rel=0.01)
    assert size({"preset": "recognition", "channels": "split"}, known) == pytest.approx(230.4e6, rel=0.01)
    unknown = Source(HOUR_MS, 50_000_000)
    assert size({"preset": "same", "channels": "split"}, unknown) == 2 * size({"preset": "same"}, unknown)


# -- availability -------------------------------------------------------------------------------------


def test_a_format_needs_its_encoder_its_muxer_and_a_worker_that_knows_formats() -> None:
    everything = [*conversions.ENCODERS, TAKES_OUTPUTS]
    mp3, wav = (Codec.MP3, FormatContainer.MP3), (Codec.PCM, FormatContainer.WAV)
    assert set(conversions.format_availability([everything, None]).values()) == {Availability.AVAILABLE}
    assert set(conversions.format_availability([None]).values()) == {Availability.UNKNOWN}
    no_lame = [name for name in everything if name != "libmp3lame"]
    found = conversions.format_availability([everything, no_lame])
    assert [key for key, status in found.items() if status != Availability.AVAILABLE] == [mp3]
    found = conversions.format_availability([[*everything, "-wav"]])
    assert [key for key, status in found.items() if status != Availability.AVAILABLE] == [wav]
    # A row of an older release lists the encoders of the presets only: it would fail such a job.
    old = ["aac", "flac", "libopus"]
    assert set(conversions.format_availability([everything, old]).values()) == {Availability.UNAVAILABLE}
    assert set(conversions.availability([everything, old]).values()) == {Availability.AVAILABLE}
    assert conversions.encoders_only([*old, TAKES_OUTPUTS, "-wav"]) == old


async def test_capabilities_list_the_formats_and_a_missing_one_is_refused(client: AsyncClient, test_settings) -> None:
    store = helpers.store_of(test_settings)
    source = await upload(client)

    async def formats() -> dict[tuple[str, str], dict[str, Any]]:
        resp = await client.get("/v1/capabilities", headers=auth_headers())
        return {(f["codec"], f["container"]): f for f in resp.json()["conversion_formats"]}

    async def convert(codec: str):
        body = {"file_id": source["id"], "format": {"codec": codec}}
        return await client.post("/v1/conversions", json=body, headers=auth_headers())

    shown = await formats()
    assert {f["status"] for f in shown.values()} == {"unknown"} and len(shown) == 6
    assert shown["opus", "ogg"]["sample_rates"][0] == {"sample_rate": 16000, "bitrates_kbps": [24, 32, 48, 64]}
    assert (shown["flac", "flac"]["default_sample_rate"], shown["mp3", "mp3"]["default_kbps_per_channel"]) == (None, 64)
    _worker(store, encoders=[*(conversions.ENCODERS - {"libmp3lame"}), TAKES_OUTPUTS])
    assert [key for key, f in (await formats()).items() if f["status"] != "available"] == [("mp3", "mp3")]
    found = error(await convert("mp3"), 422)
    assert (found["code"], found["details"]) == (
        "preset_unavailable",
        {"preset": "custom", "codec": "mp3", "container": "mp3"},
    )
    output = {"format": {"codec": "mp3"}}
    edit = {"file_id": source["id"], "operations": [RANGE], "output": output}
    refused = await client.post("/v1/edits", json=edit, headers=auth_headers())
    assert error(refused, 422)["code"] == "preset_unavailable"
    assert (await convert("opus")).status_code == 202
    _worker(store, encoders=["aac", "flac", "libopus"])  # of an older release
    assert error(await convert("opus"), 422)["code"] == "preset_unavailable"


@pytest.mark.parametrize("output", ["same", "playback", "archive"])
async def test_a_split_edit_waits_for_the_last_worker_of_an_older_release(
    client: AsyncClient, test_settings, output: str
) -> None:
    """Such a worker has the encoder, but its release refuses the option: the job would fail there."""
    store = helpers.store_of(test_settings)
    source = await upload(client)

    async def edit(**more: Any):
        body = {"file_id": source["id"], "operations": [RANGE], "output": {"preset": output, **more}}
        return await client.post("/v1/edits", json=body, headers=auth_headers())

    assert (await edit(channels="split")).status_code == 202  # nothing is known yet: it waits
    _worker(store, encoders=[*conversions.ENCODERS, TAKES_OUTPUTS])
    assert (await edit(channels="split")).status_code == 202
    _worker(store, encoders=["aac", "flac", "libopus"])
    found = error(await edit(channels="split"), 422)
    assert (found["code"], found["details"]) == ("preset_unavailable", {"preset": output, "channels": "split"})
    assert "`channels: split`" in found["message"] and "release before 0.4.0" in found["message"]
    assert (await edit(channels="keep")).status_code == 202  # as before
    split = {"file_id": source["id"], "preset": "playback", "channels": "split"}
    assert (await client.post("/v1/conversions", json=split, headers=auth_headers())).status_code == 202


# -- the routes --------------------------------------------------------------------------------------


async def test_a_bad_format_is_422_by_field(client: AsyncClient) -> None:
    source = await upload(client)

    async def refused(url: str, **body: Any) -> list[tuple[str, str]]:
        resp = await client.post(url, json={"file_id": source["id"], **body}, headers=auth_headers())
        return [(f["field"], f["message"]) for f in error(resp, 422)["fields"]]

    ((field, message),) = await refused("/v1/conversions", format={"codec": "opus", "sample_rate": 44100})
    assert field == "format.sample_rate" and "16000, 24000, 48000" in message
    ((field, message),) = await refused("/v1/conversions", format={"codec": "ac3"})
    assert field == "format.codec" and "'pcm_s16le'" in message
    assert [f for f, _ in await refused("/v1/conversions", format={"codec": "opus", "channels": 2})] == [
        "format.channels"  # ``channels`` next to it is the one that counts
    ]
    assert [f for f, _ in await refused("/v1/conversions")] == ["preset"]
    both = {"preset": "playback", "format": {"codec": "opus"}}
    assert [f for f, _ in await refused("/v1/conversions", **both)] == ["format"]
    for preset in ("same", "archive"):
        output = {"preset": preset, "format": {"codec": "opus"}}
        assert [f for f, _ in await refused("/v1/edits", operations=[RANGE], output=output)] == ["output.format"]
    # ``custom`` is what an answer says, not what a request may.
    for more in ({}, {"format": {"codec": "opus"}}):
        output = {"preset": "custom", **more}
        ((field, message),) = await refused("/v1/edits", operations=[RANGE], output=output)
        assert field == "output.preset" and "custom" not in message
        assert "preset" in [f for f, _ in await refused("/v1/conversions", **output)]


async def test_a_conversion_to_nothing_says_that_the_preset_is_missing(client: AsyncClient) -> None:
    source = await upload(client)
    for more, code in (({}, "missing"), ({"preset": None}, "invalid_value"), ({"preset": "mp3"}, "invalid_value")):
        resp = await client.post("/v1/conversions", json={"file_id": source["id"], **more}, headers=auth_headers())
        (found,) = error(resp, 422)["fields"]
        assert (found["field"], found["code"]) == ("preset", code)
        if not more:
            assert "`format`" in found["message"]


async def test_a_conversion_to_a_custom_format_shows_it(client: AsyncClient, test_settings, tmp_path: Path) -> None:
    store = helpers.store_of(test_settings)
    source = await upload(client, media_samples.tone(tmp_path / "t.wav", secs=2).read_bytes(), part_name="t.wav")
    body = {"file_id": source["id"], "format": {"codec": "mp3", "bitrate_kbps": 96}}
    headers = {**auth_headers(), "Idempotency-Key": "format-1"}
    resp = await client.post("/v1/conversions", json=body, headers=headers)
    assert resp.status_code == 202, resp.text
    asked = resp.json()["request"]["conversion"]
    assert (asked["preset"], asked["container"]) == ("custom", None)
    assert asked["format"] == {"codec": "mp3", "container": "mp3", "sample_rate": 44100, "bitrate_kbps": 96}
    assert (await client.post("/v1/conversions", json=body, headers=headers)).json()["id"] == resp.json()["id"]
    other = {**body, "format": {"codec": "mp3", "bitrate_kbps": 128}}
    assert (await client.post("/v1/conversions", json=other, headers=headers)).status_code == 409
    assert _worker(store).round(threading.Event())
    job = (await client.get(f"/v1/jobs/{resp.json()['id']}", headers=auth_headers())).json()
    assert job["status"] == "succeeded", job["error"]
    (output,) = job["result"]["outputs"]
    assert (output["codec"], output["container"], output["bitrate_kbps"], output["duration_ms"]) == (
        "mp3", "mp3", 96, 2000,
    )  # fmt: skip
    # What was made can be an input again: the service reads its own formats.
    again = {"file_id": output["file_id"], "format": {"codec": "pcm_s16le"}}
    resp = await client.post("/v1/conversions", json=again, headers=auth_headers())
    assert _worker(store).round(threading.Event())
    job = (await client.get(f"/v1/jobs/{resp.json()['id']}", headers=auth_headers())).json()
    assert job["status"] == "succeeded", job["error"]
    assert (job["result"]["outputs"][0]["container"], job["result"]["outputs"][0]["duration_ms"]) == ("wav", 2000)


def test_the_table_is_where_the_docs_say() -> None:
    """``docs/integrators/conversions.md`` has the table in full."""
    text = (Path(__file__).parent.parent / "docs/integrators/conversions.md").read_text()
    for codec, spec in output_formats.CODECS.items():
        for rate, allowed in spec.rates.items():
            if allowed.bitrates_kbps:
                assert f"| `{codec}` | {rate} | {', '.join(map(str, allowed.bitrates_kbps))} |" in text
