# Edits

*Added in 0.2.0.*

An edit job removes parts of a recording by time range: it silences them, covers them with a
beep, or cuts them out. Use it to take names, card numbers or anything else out of a call
before you keep or share it. A media worker writes the output and measures it before the job
succeeds, so a job never reports a range as removed that it did not check. Every edit returns a
time map, so you can move your own timestamps (a transcript, notes, chapters) to the output.

## Create an edit

Upload the file first (`POST /v1/files`), then:

```sh
curl -s -H "Authorization: Bearer $SPEECH_KEY" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: edit-$(uuidgen)" \
  -d '{
        "file_id": "FILE_ID",
        "operations": [
          {"start_ms": 61250, "end_ms": 64900},
          {"action": "beep", "start_ms": 130400, "end_ms": 131100},
          {"action": "cut", "start_ms": 0, "end_ms": 4000}
        ],
        "pad_ms": 150,
        "delete_source": true
      }' \
  "$SPEECH_URL/v1/edits"
```

The answer is `202` with the job (`type: edit`, `status: queued`) and its `Location`,
`/v1/jobs/{id}`. The key needs the `batch` scope. The body is JSON only (`415` otherwise).
Follow the job as any other ([Following a job](polling.md)) or register a
[webhook](webhooks.md): edits send `job.succeeded`, `job.failed` and `job.cancelled`. While it
runs, the job's stage is `editing`.

## Options

| Field | Values | Default |
|---|---|---|
| `operations` | 1 to 1000 ranges `{action, start_ms, end_ms}` or segment operations `{action, transcript_id, segment_ids}`, in any order | Required |
| `operations[].action` | `silence`, `beep`, `cut` | `silence` |
| `pad_ms` | 0 to 2000: widens every range on both sides | 0 |
| `fade_ms` | 0 to 500: fades of the kept audio at each range | 20 |
| `beep` | `{frequency_hz: 200..4000, level_db: -60..-6}` | 1000 Hz at -18 dBFS |
| `output` | `same`, a preset name, `{preset, container, channels}`, or `{format, channels}` (added in 0.4.0) | `same` |
| `stream` | Which audio stream, from 0, counting audio streams only | 0 |
| `delete_source` | Delete the input when the job succeeds | `false` |
| `retime_transcript_id` | A transcript of this file: the job also makes the output's transcript from it (added in 0.4.0, see [The output's transcript](#the-outputs-transcript)) | None |
| `priority` | 0 to 9, up to the tenant's maximum | 5 |
| `webhook_endpoint_id` | The webhook endpoint that receives this job's events (added in 0.3.0, see [Webhooks](webhooks.md#which-endpoint-gets-an-event)) | The tenant's default, else every subscribed endpoint |
| `client_ref`, `metadata` | Your own reference and JSON, returned unchanged | None |

Ranges are in milliseconds of the file you send: `start_ms` inclusive, `end_ms` exclusive and
after `start_ms`.

### The file's timeline

A range's milliseconds count from the moment a player shows as 0, the same timeline as the
service's transcripts and conversions of the file. So a time read off a player meets the sound you
hear there, also in a video whose audio starts after its picture (some screen and camera
recordings): the edited file has the time before the audio as silence (added in 0.4.0). A range may
start or lie in that silence: a cut shortens it, a beep sounds in it.
[Where time 0 is](conversions.md#where-time-0-is) has the exact rule. Encoder priming is not
counted: ffmpeg drops it where the container marks it (an MP4 edit list, Opus pre-skip, MP3's
gapless header), so `start_ms` is where you hear the sound. A gap in the recording (a recorder that paused, a sender
that leaves out packets in silence) counts with its full length and is silence in the output, so a
time read off a player or a transcript after a gap meets the same audio. An edit never works on a
part of the recording: one that cannot be read to its end fails, with `media_check_failed` or
`media_limit_exceeded` (a single gap of more than about 10 minutes, in stereo, at the operator's
default memory limit). One case differs from what a player shows:

- **A recording whose clock jumps back** (files joined end to end): nothing is dropped, and what
  follows the jump counts on from there. The same holds for MPEG-TS with a gap of more than 10
  seconds, which is closed. [The source's timeline](conversions.md#the-sources-timeline) has the
  whole rule, also for packets that arrive late.

In MPEG-TS and AVI nothing marks an encoder's priming: the first 21 to 50 ms of the audio are
silence that a player plays too, so it moves no time.

### Operations by transcript segment

*Added in 0.3.0.*

Instead of a range, an operation can name segments of a transcript the service made of this
file:

```json
{"action": "beep", "transcript_id": "TRANSCRIPT_ID", "segment_ids": [4, 5, 9]}
```

- `segment_ids` are the transcript's `segments[].id` (1 to 1000 of them). Each segment's
  `start_ms` to `end_ms` becomes a range of the operation's action; `pad_ms` widens it and every
  range rule below applies.
- The transcript must be of this file: its `source.timeline.file_id` is the edit's `file_id`.
  Another file's transcript, an unknown or deleted transcript, or a segment id the transcript
  does not have is refused with `422 invalid_params` naming the operation. A transcript larger
  than `TRANSCRIPT_RENDER_MAX_MB` gets `413 too_large`; reading it takes one of the tenant's
  render slots, like a transcript view (`503 busy` beyond them). The `batch` scope is enough:
  the service reads only the segments' times, never their text, and only your tenant's
  transcripts.
- The ranges are taken when you submit the edit: the job stores them in
  `request.edit.operations` (after the ranges you gave) and the segment operations in
  `request.edit.segments`. Deleting the transcript afterwards changes nothing.
- 1000 ranges at most in all, segments included.
- Mixing is fine: some operations as ranges, some as segments. A segment range that overlaps a
  range of another action is refused with `422 invalid_ranges`, naming the operation and the
  segment.

### Actions

- **`silence`** turns the range into digital silence. The length of the recording is kept, so
  every timestamp stays where it was.
- **`beep`** replaces the range with a sine tone (`beep`), so a listener hears that something
  was removed. The tone fades in and out inside the range. The length is kept.
- **`cut`** removes the range: everything after it moves earlier. Use the time map to move
  your timestamps.

### How ranges are applied

The worker sorts the ranges and applies these rules. `result.applied` lists the ranges as they
ran.

- **Ranges of the same action** that overlap or touch are merged into one.
- **Ranges of different actions must not overlap** (touching is fine). An overlap is refused
  with `422 invalid_ranges`, naming the later range.
- **`pad_ms`** widens every range on both sides, never past the start or the end of the
  recording and never into a range of another action: two padded ranges of different actions
  meet halfway between them. Word timings from a transcript are not exact to the millisecond:
  when your ranges come from word times, send `pad_ms` 100 to 200.
- **A range that ends after the recording** ends with it. The job succeeds with the warning
  `range_clamped` (`segments` says how many).
- **A range that starts at or after the end** of the recording fails the job with
  `range_out_of_bounds`. When the file was probed before (its `media` is set and it has no
  video), it is refused at once with `422 invalid_ranges`.

### Fades

The kept audio fades out over `fade_ms` before each range and back in after it, also at the join
of a cut, so the edit does not click. The fade lies in the kept audio, never in the range: a
silenced range is silent from its first sample to its last, and a cut removes exactly its
length. A kept stretch shorter than two fades fades over half its length on each side. At the
start or end of the recording there is nothing to fade. `fade_ms: 0` switches fades off.

### The output

- **`same`** (default) keeps the source's codec where the service writes it: an Opus source
  becomes `playback` (WebM from Matroska or WebM, else Ogg), an AAC source `playback-aac`.
  Anything else becomes lossless `archive` FLAC (16-bit from 16-bit PCM and telephone codecs,
  else 24-bit), so an edit of a WAV, FLAC or MP3 file loses
  nothing more.
- **A preset** (`playback`, `playback-aac`, `recognition`, `archive`) picks the format as for a
  [conversion](conversions.md#presets). As an object, `container` (`webm` or `ogg`,
  `playback` only) and `channels` (`keep`, `mono` or, since 0.4.0, `split`; recognition audio is
  always mono) refine it.
- **A format of your own** (added in 0.4.0), as for a
  [conversion](conversions.md#a-format-of-your-own): `{"format": {"codec": "mp3"}, "channels": "mono"}`.
  It stands in place of `preset`, `same` included.
- **Channels** are kept by default (at most 2 for a lossy codec, 8 for a lossless one).
  Every channel is edited. `mono` mixes them down to one.
- The output is audio only, without the source's metadata. Opus is written in VoIP mode, which
  keeps a silenced range silent to its edges.

### One output per channel

*Added in 0.4.0.*

With `channels: split`, the edit writes one mono file per channel of the stream, in channel order,
for call recordings with one side on each channel:

```json
{"file_id": "FILE_ID", "operations": [{"start_ms": 61250, "end_ms": 64900}],
 "output": {"preset": "playback", "channels": "split"}}
```

- **The same ranges are applied to every channel.** What one side says is often heard faintly on
  the other's channel, so a range read off one of them is removed from both.
- Each file is decoded from its own channel and checked on its own. When one fails its check, the job
  fails and none is kept.
- `result.output_file_ids` and `result.outputs` list them, `outputs[].channel` says which is which,
  from 0. They are equally long and share `result.time_map`, whose `output_file_id` is `null`.
- `result.verification` is the worst of them: the loudest silence, the least pure beep.
- The usage record counts the audio of all of them, as for a split conversion.
- A stream of more than 8 channels fails with `too_many_channels`. A mono stream gives one file.
- While a media worker of a release before 0.4.0 runs, it is refused with `422 preset_unavailable`
  and `details.channels: "split"`, whatever the preset: such a worker does not know it.
- It works with every preset, with a `format`, with `same`, with `delete_source` and with
  `retime_transcript_id`, which makes [one transcript for all of them](#the-outputs-transcript).

## Verification

The worker decodes the source once, edits the samples, encodes the output, then decodes the
output again and measures it. The job succeeds only when every check passes:

1. **Format.** One audio stream with the output's codec, sample rate and channels, which
   decodes from start to end (`-xerror`), and whose header agrees with what it holds (as for
   [conversions](conversions.md#verification)).
2. **Silence.** In every `silence` range, no sample of any channel peaks above **-80 dBFS**.
   Lossy codecs spread a little sound over the edge of a range, so the measure leaves out a
   guard at each edge: **60 ms for Opus, 47 ms for AAC, none for FLAC** in the presets. A
   [format of your own](conversions.md#a-format-of-your-own) has the guard of its codec and sample
   rate in the table below.
3. **Beep.** In every `beep` range (inside its tone fades and the guard, at most one second at
   its middle), at least **90 %** of the energy is at the tone's frequency, and the level is
   within **3 dB** of `level_db`.
4. **Length.** The output's decoded length is the source's decoded length less the cuts,
   within **50 ms**.

A range has to be long enough to measure: twice the guard plus 10 ms (130 ms for Opus, 104 ms
for AAC, 1 ms for FLAC), plus twice the tone fade for a beep. A shorter range fails the job with
`range_too_short` (or `422 invalid_ranges` at once, when the file was probed before). Pick
`output: archive`, or a longer `pad_ms`, for very short ranges.

The guards of a format of your own, which may have a lower bit rate than the presets, and the
shortest `silence` range (added in 0.4.0):

| Codec | Sample rate | Guard | Shortest range |
|---|---|---|---|
| `opus` | any | 80 ms | 170 ms |
| `aac` | 22050 | 93 ms | 196 ms |
| `aac` | 24000 | 86 ms | 182 ms |
| `aac` | 32000 | 64 ms | 138 ms |
| `aac` | 44100 | 47 ms | 104 ms |
| `aac` | 48000 | 43 ms | 96 ms |
| `mp3` | 16000 | 80 ms | 170 ms |
| `mp3` | 22050, 24000 | 60 ms | 130 ms |
| `mp3` | 32000 | 45 ms | 100 ms |
| `mp3` | 44100, 48000 | 35 ms | 80 ms |
| `flac`, `pcm_s16le` | any | none | 1 ms |

The guard is left out of the measurement, not of the edit: the range is silenced from its first
sample to its last before it is encoded, and what a codec spreads into the guard is the kept sound next to
it. Stereo Opus at 24 or 32 kbit/s very rarely keeps a trace above -80 dBFS for longer than its
guard; the edit then fails with `media_check_failed`, and a higher `bitrate_kbps` writes it. At a
`sample_rate` of 8000
a beep above 3600 Hz fails the job with `beep_too_high`.

`result.verification` reports what was measured:

```json
{"silence_max_dbfs": -80, "silence_peak_dbfs": -91.4, "beep_min_tone_share": 0.97,
 "expected_duration_ms": 1820300, "decoded_duration_ms": 1820310}
```

`silence_peak_dbfs` is the loudest peak found in any silenced window (null for digital silence
or no silenced range); `beep_min_tone_share` the smallest tone share of any beep (null without
beeps). A failed check fails the job with `media_check_failed` and keeps nothing: no output
file, no blob, and the source is not deleted.

## Results

A succeeded job's `result`:

```json
{
  "output_file_ids": ["0193b340-1c2d-7e3f-8a4b-5c6d7e8f9a0b"],
  "outputs": [{"file_id": "0193b340-1c2d-7e3f-8a4b-5c6d7e8f9a0b", "channel": null, "container": "webm",
               "codec": "opus", "sample_rate": 48000, "channels": 1, "bitrate_kbps": 32,
               "duration_ms": 1820300}],
  "applied": [
    {"action": "cut", "start_ms": 0, "end_ms": 4150},
    {"action": "silence", "start_ms": 61100, "end_ms": 65050},
    {"action": "beep", "start_ms": 130250, "end_ms": 131250}
  ],
  "verification": {"...": "..."},
  "time_map": {"...": "see below"},
  "source_deleted": true,
  "deletion_receipt": {"id": "0193b341-...", "cause": "delete_source", "file_ids": ["0193b2f0-..."],
                       "blobs": 1, "blobs_removed": 1, "...": "..."}
}
```

- **`output_file_ids`** names the output (with `channels: split` one per channel), a file of its own (`GET /v1/files/{id}`,
  `GET /v1/files/{id}/content`): `role: edited`, `derived_from` the input, `media` its probe.
  It expires with the input (the input's `expires_at`).
- **`applied`** lists the ranges as they ran: sorted, merged, padded and clamped.
- **`source_deleted`** and **`deletion_receipt`**: see [Deleting the source](#deleting-the-source).
  `deletion_receipt` is the receipt as the job succeeded (`completed_at` null: the contents are
  being removed); `GET /v1/deletion-receipts/{id}` shows how many went, and when.
- **`retimed_transcript_id`** (added in 0.4.0): the output's transcript, with
  `retime_transcript_id`; else `null`. `transcript_expires_at` is when retention deletes it.

Usage records of kind `edit` count the audio of the output, or of all outputs together.

## The time map

The time map says where a moment of the source is in the output. Its format is
`speech-time-map`, version 1; its JSON Schema is
[`schemas/speech-time-map-1.json`](https://github.com/specivo/specivo-speech/blob/main/schemas/speech-time-map-1.json),
shared by edits and [conversions](conversions.md#results).

```json
{
  "format": "speech-time-map", "version": 1,
  "job_id": "0193b33f-0a0b-7c0d-8e0f-101112131415",
  "source_file_id": "0193b2f0-5b11-7aa0-8f3e-1c9d4b7a6e52",
  "output_file_id": "0193b340-1c2d-7e3f-8a4b-5c6d7e8f9a0b",
  "source_duration_ms": 10000, "output_duration_ms": 8500, "identity": false,
  "spans": [
    {"kind": "keep",    "src_start_ms": 0,    "src_end_ms": 2000,  "out_start_ms": 0,    "out_end_ms": 2000},
    {"kind": "silence", "src_start_ms": 2000, "src_end_ms": 3000,  "out_start_ms": 2000, "out_end_ms": 3000},
    {"kind": "keep",    "src_start_ms": 3000, "src_end_ms": 5000,  "out_start_ms": 3000, "out_end_ms": 5000},
    {"kind": "cut",     "src_start_ms": 5000, "src_end_ms": 6500,  "out_start_ms": 5000, "out_end_ms": 5000},
    {"kind": "keep",    "src_start_ms": 6500, "src_end_ms": 10000, "out_start_ms": 5000, "out_end_ms": 8500}
  ]
}
```

- **Spans** follow the source in order without gaps, from 0 to `source_duration_ms`, and the
  output in order from 0 to `output_duration_ms`.
- **`keep`, `silence` and `beep`** are linear: a time `t` in the span maps to
  `out_start_ms + (t - src_start_ms)`. Silence and beep spans keep their length; they say what
  happened there.
- **`cut`** has no length in the output: every `t` in it maps to its `out_start_ms`, the join.
- **`identity`** is true when the output's timeline is the source's (an edit without cuts, a
  whole conversion): every time stays where it is.
- `output_file_id` names the output (null for a job with several outputs, `channels: split`: they
  share one map); `source_duration_ms` is the source's decoded length.

The worked example above: a source of 10 s with a silence from 2.0 to 3.0 s and a cut from 5.0
to 6.5 s.

| Source time | Span | Output time |
|---|---|---|
| 1500 | keep | 1500 |
| 2500 | silence | 2500 (silent now) |
| 4999 | keep | 4999 |
| 5000 | cut | 5000 (the join) |
| 6000 | cut | 5000 (removed) |
| 6500 | keep | 5000 |
| 9000 | keep | 7500 |

### Moving your timestamps

To move a time: find the span with `src_start_ms <= t < src_end_ms` (the last span also takes
`t == src_end_ms`), then apply its rule. To move a range (a transcript segment, a word), move
both ends; a range that lies wholly in a cut was removed, so drop it. A range that straddles a
cut becomes shorter by the part cut.

```python
from bisect import bisect_right


def map_time(spans: list[dict], t: int) -> int:
    """A source time in milliseconds to the output's timeline."""
    starts = [s["src_start_ms"] for s in spans]
    span = spans[max(bisect_right(starts, t) - 1, 0)]
    if span["kind"] == "cut":
        return span["out_start_ms"]
    return span["out_start_ms"] + (t - span["src_start_ms"])


def map_range(spans: list[dict], start: int, end: int) -> tuple[int, int] | None:
    """A source range to the output's; None when nothing of it is left."""
    out = (map_time(spans, start), map_time(spans, end))
    return out if out[0] < out[1] else None
```

A redacted recording needs a redacted transcript, not a moved one: for the service's own
transcripts, let the edit make it, as the next section says.

### The output's transcript

*Added in 0.4.0.*

With `retime_transcript_id`, the edit also makes the transcript of its output: a new transcript
with the times of the edited file and without what was said in the edited ranges. Send the id of
a transcript of the file you edit:

```sh
curl -s -H "Authorization: Bearer $SPEECH_KEY" \
  -H "Content-Type: application/json" \
  -d '{
        "file_id": "FILE_ID",
        "operations": [{"action": "beep", "start_ms": 61250, "end_ms": 64900}],
        "pad_ms": 150,
        "retime_transcript_id": "TRANSCRIPT_ID",
        "delete_source": true
      }' \
  "$SPEECH_URL/v1/edits"
```

The new transcript is `result.retimed_transcript_id`. Read it with `GET /v1/transcripts/{id}` or
`GET /v1/jobs/{id}/transcript`, as any other. It belongs to the edit job: it has that job's
`client_ref` and `metadata`, its own expiry (the transcript period), and goes with
`DELETE /v1/jobs/{id}`. Its `source.timeline` names the output (`file_id`), the edit (`edit_id`)
and the transcript it came from (`derived_from`). The old transcript never changes.

An edit with `channels: split` makes one new transcript: its outputs have one timeline.
`source.timeline.file_id` names the first output, and the service takes the transcript for every
output of that edit, in `retime_transcript_id` and in `operations[].transcript_id` of the next one.

What happens to a segment, for `silence`, `beep` and `cut` alike, with the ranges as they ran
(`result.applied`: padded, merged, clamped):

| The segment | Becomes |
|---|---|
| Touches no range | The same segment at its new time, with `text_raw: null` |
| Lies wholly in a range | Removed |
| Touches a range, and has word times | The words that overlap the range at all, even by a millisecond, are removed from `words` and `text`, with the punctuation that belongs to them. The rest of the text stays as it was written. Flag `edited`. Removed when no word is left |
| May touch a range, and its words, or some of them, have no times | **Kept whole**: nobody can tell which words were in the range. Flag `edited_range_overlap` |

- **Check for `text_not_trimmed`.** When a segment was kept whole, the job and the transcript
  carry this warning with `segments` (how many) and `segment_ids` (which ones, in the new
  transcript). Their text may hold what the range removed. Review them, or widen the range to
  the whole segment and edit again. Word times need an aligner for the language, or a
  recogniser that gives them ([Transcript format](transcript-format.md#segments)).
- A segment with an untimed word (an aligner often times no numbers) is as long as its *timed*
  words, and the untimed one may have been said up to a whole recognition chunk away. So a range
  up to 30.5 seconds before or after such a segment counts as touching it, and after a remote
  recogniser, whose chunks can be long, any range does. Expect more `edited_range_overlap` than
  strictly needed: a needless flag costs a look, a missing one would hide a leak. A segment with
  no word times at all counts half a second longer on both sides.
- A word whose start equals its end counts half a second longer on both sides, so it may go with a
  range next to it.
- Word times are not exact. `pad_ms` of 100 to 200 covers the difference in the audio and in the
  text.
- `text_raw` is `null` on every segment, touched or not: the raw text has no times to cut by, and
  it can hold a word of the segment next to it. `confidence` is `null` on a segment with either
  flag.
- Languages, speakers, sample ranges, counts and warnings are computed from the segments that
  are left. Speaker ids are numbered again (`S1` is the first to speak in the new transcript),
  segment ids too. Detected language shares (`stages[].detected`) are left out, and so is
  every field the service does not know.
- When everything was removed, the transcript has no segments.

The transcript must be your tenant's, not deleted, and on the timeline of the file you edit:
the file's own transcription, or for an edit's output the transcript that edit made. So a chain
of edits carries its transcript along: pass each edit's output and its
`retimed_transcript_id` to the next. Transcripts are of a file's first audio stream, so `stream`
must be 0. Anything else is `422 invalid_params` on
`retime_transcript_id`. A transcript above 32 MB of JSON (a day of speech with word times is about
18 MB), or above `TRANSCRIPT_RENDER_MAX_MB` when that is less, is `413 too_large`. If the transcript is deleted or expires before the job ends, the job
fails with `transcript_missing` and stores nothing.

### A chain of edits

*Added in 0.3.0.*

`GET /v1/edits/{id}/time-map` (scope `read`) returns an edit's time map. With
`?relative_to=<file id>` it returns the map from an earlier file instead: when the edit's input
was made from that file by conversions and edits, their maps are composed in order. The answer
has the same format, with `source_file_id` the file you named and `job_ids` the jobs it is made
of, oldest first; `job_id` and `output_file_id` are still the edit's own. Without
`relative_to`, or with the edit's own input, it returns the map in the job's `result.time_map`.

```sh
curl -s -H "Authorization: Bearer $SPEECH_KEY" \
  "$SPEECH_URL/v1/edits/EDIT_ID/time-map?relative_to=UPLOAD_ID"
```

```mermaid
flowchart LR
    U[Upload] -- conversion map --> C[Converted file]
    C -- first edit's map --> E1[Edited file]
    E1 -- second edit's map --> E2[Edited file]
    U -. "time-map?relative_to=upload: the three maps composed" .-> E2
```

The service walks back from the edit's input through the files with role `converted` or
`edited` and the succeeded jobs that wrote them, at most 32 steps. An upload's internal
recognition copy is not part of a chain.

- A moment that any step cut maps to that step's cut point; a stretch silenced by one edit and
  kept by the next stays `silence`.
- When a step's output is a few milliseconds longer than the next step measured it (at most
  50 ms), the extra stays audio; a larger difference maps to the end as `cut`.
- The maps are kept with the job records, not the media: a chain stays known after its files
  are deleted, and ends where a job record is gone (retention, `DELETE /v1/jobs/{id}`).
- `404` for a job that is not an edit, another tenant's, or one that failed or was cancelled;
  `409 job_active` while it is queued or running; `422 invalid_params` on `relative_to` when the
  service has no record of a chain from that file (or the value is not a file id).

You can also compose the maps yourself: map from the first source to the first output, then
with the second job's map to its output.

## Deleting the source

With `delete_source: true`, the input file is deleted in the same transaction in which the job
succeeds, after the output passed every check. With it go the files that hold its audio: its
recognition copy and its conversions (`role: converted`), and theirs, however deep. The edit's
own output holds other audio and stays. The rows stay as `deleted` tombstones without
`filename`, `client_ref`, `metadata` and `sha256`; their contents are removed from the blob
store right after the job's success is committed. A content that cannot be removed then belongs
to no live file, and the blob sweep removes it within `BLOB_ORPHAN_GRACE_SECS`. A job that fails
deletes nothing.

Transcripts of the input stay, but for one: with `retime_transcript_id` (added in 0.4.0) that
transcript is deleted too, in the same transaction and on the same receipt
(`transcript_ids`), and a `transcript.deleted` webhook event with cause `delete_source` is sent.
Delete any other transcript of the input yourself (`DELETE /v1/transcripts/{id}`).

`delete_source` is accepted only for an uploaded file (`role: source`). A file made from another
one (a conversion, an edit's output) shares its audio with that upload, which would stay: such a
request is refused with `422 invalid_params` on `delete_source`. Edit the upload instead, or
delete it yourself.

When another queued or running job reads one of those files, nothing is deleted: the job still
succeeds, with `result.source_deleted: false` and the warning `source_in_use`. The transcript of
`retime_transcript_id` stays too. Delete the input (and the transcript) yourself when that job is
done.

### Deletion receipts

Every deletion of files writes a receipt: `DELETE /v1/files/{id}`, `DELETE /v1/jobs/{id}` (for
its outputs; the job's transcript has a receipt of its own since 0.4.0), `delete_source`, and a job's `retention.source: delete_on_success`. Read it with
`GET /v1/deletion-receipts/{id}` (scope `read`):

```json
{
  "id": "0193b341-7a2b-7c3d-9e4f-50607080a0b0",
  "cause": "delete_source",
  "file_ids": ["0193b2f0-5b11-7aa0-8f3e-1c9d4b7a6e52", "0193b2f1-..."],
  "key_id": "0193a000-...",
  "job_id": "0193b33f-0a0b-7c0d-8e0f-101112131415",
  "blobs": 2, "blobs_removed": 2,
  "deleted_at": "2026-12-05T10:15:02.120Z",
  "completed_at": "2026-12-05T10:15:02.120Z"
}
```

- **`cause`**: `api`, `delete_source`, `retention` or `job_delete`.
- **`file_ids`**: the file asked for first, then those that held the same audio.
- **`transcript_ids`**: the transcripts that went; for `delete_source`, the one that was re-timed
  (added in 0.4.0).
- **`blobs`** stored contents were to be removed, **`blobs_removed`** were. Fewer removed means a
  storage call failed; the rest belongs to no live file and the blob sweep removes it within
  `BLOB_ORPHAN_GRACE_SECS`.
- The `204` of `DELETE /v1/files/{id}` and `DELETE /v1/jobs/{id}` names the receipt in a
  `Deletion-Receipt` header (absent when nothing was live to delete).
- `blobs_removed` counts what the deletion itself removed; contents the blob sweep removed later
  are not added to it. The receipt is the record of the deletion (what was marked deleted, by
  whom, when); the sweep removes content that no live file refers to and keeps no list of what
  each deletion left, so a receipt is never completed later.
- A job's `retention.source: delete_on_success` deletes the input and its recognition audio,
  never a conversion of it: those are the client's own (`DELETE /v1/files/{id}` and
  `delete_source` take them along).
- Receipts are kept when the files are gone (this release does not expire them). They say nothing about backups, copies you
  downloaded, or blocks on the storage device.

## Deleting

- **`DELETE /v1/jobs/{id}`** deletes the job, its output and (added in 0.4.0) the transcript it
  made, never its input. Since 0.3.0 its
  `204` always carries a `Deletion-Receipt` header.
- **`DELETE /v1/files/{output}`** deletes the output and keeps the job.
- **Deleting the input** (`DELETE /v1/files/{input}`) keeps a finished edit's output.

## Errors

At submit: `404` (no such file of your tenant), `409` `file_not_ready`, `file_deleted`,
`file_failed`, `idempotency_key_reused`, `idempotency_key_in_progress`, `415` (not JSON), `422`
`invalid_params` (a field out of its rules, a `stream` the probed file lacks, a segment operation
that cannot be resolved, a `retime_transcript_id` that is not a transcript of this file), `413 too_large` (a transcript
too large to take segments from or to re-time, see [The output's transcript](#the-outputs-transcript)), `invalid_ranges`
(overlapping ranges of different actions; once the file was probed, a range after its end or too
short to verify), `priority_not_allowed`, `preset_unavailable` (added in 0.3.0: an explicit
output preset whose encoder or muxer the media workers lack, see
[Conversions](conversions.md#which-presets-this-deployment-can-write); with `output: same` it is
checked only once the source's codec is known from a stored probe, otherwise by the worker; since
0.4.0 also `channels: split` while a media worker of an older release runs),
`503 busy` (no free render slot to read a transcript's segments). Added in 0.3.0, the tenant's
limits: `429 queue_full`, `429 quota_exceeded`, `413 too_large` ([Rate limits and
quotas](limits.md)).

A failed job's `error.code`:

| Code | Why |
|---|---|
| `quota_exceeded` | Added in 0.4.0. Once the input was probed, the expected output did not fit in the tenant's [storage quota](limits.md#admission-at-submit). Delete files, then retry the job |
| `range_out_of_bounds` | A range starts at or after the end of the recording |
| `range_too_short` | A range is too short to verify in the output's codec |
| `beep_too_high` | `beep.frequency_hz` is above 45 % of the output's sample rate (a telephone recording at 8 kHz edited to `archive` takes at most 3600 Hz) |
| `media_check_failed` | The output did not pass its checks (format, silence, beep, length), or the recording holds more audio than its size lets expect ([bit rates](conversions.md#recordings-of-very-low-bit-rate)): an edit never drops the rest |
| `stream_not_found` | The `stream` does not exist in the file |
| `preset_unavailable` | Added in 0.3.0. The media worker that took the job has no encoder or no muxer for the output's preset |
| `transcript_missing` | Added in 0.4.0. The transcript of `retime_transcript_id` was deleted or expired before the job ended. Nothing was stored or deleted |
| `retime_failed` | Added in 0.4.0. That transcript could not be read, is larger than 32 MB of JSON, or is on another file's timeline. Nothing was stored or deleted |
| `unsupported_input`, `format_not_allowed`, `no_audio_stream`, `too_many_streams`, `duration_too_long`, `file_too_large` | As for [conversions](conversions.md#errors) |
| `media_limit_exceeded` | A limit of the deployment, including `MEDIA_MAX_OUTPUT_BYTES` for the decoded audio the edit works on |
| `media_failed`, `source_missing`, `invalid_request` | As for conversions |

None is retried automatically.

## What's next

- [Conversions](conversions.md)
- [Following a job](polling.md)
- [Webhooks](webhooks.md)
- [Errors](errors.md)
- [The media sandbox](../security/media-sandbox.md)
