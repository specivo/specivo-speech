# Transcript format

A transcript is a JSON document, format `speech-transcript` version 1. It is stored once, when
the job succeeds, and never changes. WebVTT, SubRip and plain text are exports derived from it on
request.

- The JSON Schema is `schemas/speech-transcript-1.json` in the repository (JSON Schema 2020-12),
  generated from the service's own model, so the two cannot disagree.
- Get it with `GET /v1/jobs/{id}/transcript` or `GET /v1/transcripts/{id}` (the id is the job's
  `result.transcript_id`).
- An edit with `retime_transcript_id` makes a new transcript for its output (added in 0.4.0; its id is
  `result.retimed_transcript_id`): the same format, without what was said in the edited ranges.
  See [The output's transcript](edits.md#the-outputs-transcript).
- The document carries no expiry, so its format stays the same. The job shows when retention
  deletes it, in `result.transcript_expires_at` (added in 0.3.0; see
  [Following a job](polling.md#job-status)).

## Example

A short English meeting with two speakers, recognised by `whisper-small`, aligned by
`wav2vec2-base-960h-en` and diarized by `pyannote-community-1`:

```json
{
  "format": "speech-transcript",
  "version": 1,
  "id": "0193b2f4-1a2b-7c3d-8e4f-5a6b7c8d9e0f",
  "job_id": "0193b2f1-02aa-7e0f-b1c4-77d2a9f0c3e8",
  "created_at": "2026-12-04T09:12:41.508Z",
  "complete": true,
  "client_ref": "meeting-42",
  "metadata": null,
  "source": {
    "file_id": "0193b2f0-9c1d-7b2e-a3f4-0d5e6f7a8b9c",
    "duration_ms": 9800,
    "channels": 1,
    "timeline": {"file_id": "0193b2f0-9c1d-7b2e-a3f4-0d5e6f7a8b9c", "edit_id": null, "derived_from": null}
  },
  "request": {
    "language": "en",
    "tier": "balanced",
    "models": {"recognition": null, "alignment": null, "diarization": null},
    "word_timings": "preferred",
    "diarization": {"mode": "preferred"},
    "retention": {"source": "keep"}
  },
  "languages": [{"code": "en", "speech_ms": 7480, "share": 1.0}],
  "stages": [
    {"stage": "vad", "status": "ok", "location": "local", "model": "silero-vad-v6", "library": "faster-whisper 1.2.1", "device": "cpu", "duration_ms": 41},
    {"stage": "language_id", "status": "skipped", "reason": "not_needed"},
    {"stage": "recognition", "status": "ok", "location": "local", "model": "whisper-small", "library": "faster-whisper 1.2.1", "device": "cpu", "duration_ms": 2310},
    {"stage": "alignment", "status": "ok", "location": "local", "model": "wav2vec2-base-960h-en", "library": "whisperx 3.8.5", "device": "cpu", "duration_ms": 388, "word_unit": "word"},
    {"stage": "diarization", "status": "ok", "location": "local", "model": "pyannote-community-1", "library": "pyannote.audio 4.0.4", "device": "cpu", "duration_ms": 1904},
    {"stage": "punctuation", "status": "skipped", "reason": "native"}
  ],
  "speakers": [
    {"id": "S1", "label": "Speaker 1", "speech_ms": 5280, "segment_count": 2, "sample_ranges": [{"start_ms": 420, "end_ms": 3100}], "channel": null},
    {"id": "S2", "label": "Speaker 2", "speech_ms": 2200, "segment_count": 1, "sample_ranges": [{"start_ms": 3600, "end_ms": 5800}], "channel": null}
  ],
  "segments": [
    {
      "id": 0, "start_ms": 420, "end_ms": 3100, "speaker": "S1", "language": "en",
      "text": "Good morning, everyone.", "text_raw": null, "confidence": null,
      "words": [
        {"w": "Good", "start_ms": 420, "end_ms": 690, "conf": 0.98},
        {"w": "morning,", "start_ms": 700, "end_ms": 1180, "conf": 0.97},
        {"w": "everyone.", "start_ms": 1300, "end_ms": 3100, "conf": 0.95}
      ],
      "word_timings": "aligned", "flags": []
    },
    {
      "id": 1, "start_ms": 3600, "end_ms": 5800, "speaker": "S2", "language": "en",
      "text": "Hi. Shall we start with the roadmap?", "text_raw": null, "confidence": null,
      "words": [
        {"w": "Hi.", "start_ms": 3600, "end_ms": 3880, "conf": 0.99},
        {"w": "Shall", "start_ms": 4100, "end_ms": 4320, "conf": 0.96},
        {"w": "we", "start_ms": 4330, "end_ms": 4450, "conf": 0.97},
        {"w": "start", "start_ms": 4460, "end_ms": 4800, "conf": 0.98},
        {"w": "with", "start_ms": 4810, "end_ms": 4980, "conf": 0.97},
        {"w": "the", "start_ms": 4990, "end_ms": 5100, "conf": 0.99},
        {"w": "roadmap?", "start_ms": 5110, "end_ms": 5800, "conf": 0.93}
      ],
      "word_timings": "aligned", "flags": []
    },
    {
      "id": 2, "start_ms": 6200, "end_ms": 8800, "speaker": "S1", "language": "en",
      "text": "Yes, the roadmap first.", "text_raw": null, "confidence": null,
      "words": [
        {"w": "Yes,", "start_ms": 6200, "end_ms": 6560, "conf": 0.98},
        {"w": "the", "start_ms": 6700, "end_ms": 6820, "conf": 0.99},
        {"w": "roadmap", "start_ms": 6830, "end_ms": 7400, "conf": 0.94},
        {"w": "first.", "start_ms": 7420, "end_ms": 8800, "conf": 0.96}
      ],
      "word_timings": "aligned", "flags": []
    }
  ],
  "warnings": [],
  "stats": {"segment_count": 3, "word_count": 14, "speech_ms": 7480}
}
```

## Fields

| Field | Meaning |
|---|---|
| `format`, `version` | Always `"speech-transcript"` and `1` for this format |
| `id`, `job_id`, `created_at` | The transcript, the job that made it, and when |
| `complete` | `true` for a finished transcript |
| `client_ref`, `metadata` | As submitted with the job; the service never reads them |
| `source` | The file the job transcribed: `file_id`, `duration_ms`, `channels`, and `timeline`, the file whose playback the times refer to. In a re-timed transcript `duration_ms` is the edited file's, `timeline.file_id` that file (of an edit with one output per channel the first; the times are those of all of them), `timeline.edit_id` the edit job and `timeline.derived_from` the transcript it was made from |
| `request` | The effective options after defaults: language, tier, pins, `word_timings`, `diarization`, retention; with detection also `language_candidates`, `code_switching` and `models.recognition_by_language` (added in 0.2.0) |
| `languages[]` | Each language with its speech time and share, largest first |
| `stages[]` | What ran: one record per stage (see below) |
| `speakers[]` | `S1`, `S2`, ... in order of first speech, with a generic `label` ("Speaker 1"), speech time, segment count and a sample range to play |
| `segments[]` | The text, in time order (see below) |
| `warnings[]` | What a preferred stage could not do. In a re-timed transcript also `text_not_trimmed` (added in 0.4.0), with `segment_ids`: segments whose text was kept whole and may hold what an edited range removed |
| `stats` | `segment_count`, `word_count` (whitespace-separated tokens), `speech_ms` |

### Segments

| Field | Meaning |
|---|---|
| `id` | The segment's position from 0 |
| `start_ms`, `end_ms` | Integer milliseconds from the start of the timeline's file, the moment a player shows as 0 ([where time 0 is](conversions.md#where-time-0-is)); `end_ms > start_ms` |
| `speaker` | An id from `speakers`, or `null` without diarization |
| `language` | The language the segment was routed to and recognised as. With `code_switching: segments` it is detected per chunk, so segments of one transcript may differ ([Languages](languages.md)) |
| `text` | Display text: punctuated where the recogniser punctuates, Unicode NFC, single spaces |
| `text_raw` | The recogniser's plain form (no punctuation or casing) when it has one, else `null`. Always `null` in a re-timed transcript (added in 0.4.0) |
| `confidence` | 0 to 1, comparable only within one recogniser, or `null` |
| `words` | `null` when unknown, else a non-empty list of `{w, start_ms, end_ms, conf}` inside the segment; `w` is the word as it appears in `text`, with its punctuation |
| `word_timings` | Where the word times came from: `native` (the recogniser), `aligned` (the aligner), `unavailable`, `failed`, `not_requested` |
| `flags` | Known values: `forced_cut` (the segment touches a cut made inside speech, where no pause was near enough), `overlap`, `low_confidence`; added in 0.4.0, in a re-timed transcript: `edited` (an edited range touches the segment; the words in it are gone) and `edited_range_overlap` (an edited range touches it, or may, and its words have no usable times: the text is whole); the list may grow |

A segment is at most 30 seconds long, never spans two speakers, and ends at a sentence end when
the text is punctuated.

### Stages

Each record has `stage` (`vad`, `language_id`, `recognition`, `alignment`, `diarization`,
`punctuation`), `status` and, when it ran, `model`, `library` (with its version), `location`,
`device` and `duration_ms`. Added in 0.2.0: `language_id` has `candidates` (when the request
gave them) and `detected`, the languages found with their `share`, largest first; `alignment`
has `skipped_languages` when some languages had no aligner. Added in 0.4.0: a stage that ran on
a remote engine (a vendor's speech API, only when the deployment, the tenant and the key allow
it) has `location: remote`, `vendor` and, when known, `region`, and no `device`; every other
stage has `location: local`.

| `status` | `reason` | Meaning |
|---|---|---|
| `ok` | | It ran |
| `partial` | `failed`, `no_turn`, `no_model` | It ran but not for every segment: alignment failed on some, some segments fell into no speaker turn, or some languages had no aligner (`skipped_languages`) |
| `skipped` | `native` | The recogniser did this itself (Whisper punctuates; GigaAM gives word times) |
| `skipped` | `not_needed`, `not_requested`, `no_model` | Not needed (the language was given), not asked for, or no model on this deployment |
| `failed` | `failed`, `not_finished` | It failed, and the job went on because the stage was preferred |

## Reading it safely

- **Ignore fields you do not know.** Inside version 1 fields are only added. Removing or
  redefining a field makes version 2, with a new schema file.
- Values listed as `x-known-values` in the schema (`warnings[].code`, `segments[].flags`,
  `stages[].stage`, `stages[].reason`) may grow: treat an unknown value as unknown, not as an
  error.
- Rules the schema cannot express, and the service checks before it stores a transcript:
  segment ids equal their positions; segments are sorted by `start_ms`; `end_ms > start_ms`;
  `speaker` is `null` or an id of `speakers`; words are sorted and lie inside their segment;
  `stats.segment_count` is the number of segments.
- Speaker ids are valid inside one transcript only. The service knows no names.

## Views

Query parameters of `GET /v1/jobs/{id}/transcript` and `GET /v1/transcripts/{id}`:

| Parameter | Effect |
|---|---|
| `format` | `json` (default), `vtt`, `srt`, `txt` |
| `words` | JSON: `false` sets every `words` to `null` (and keeps `word_timings` as recorded). Default `true` |
| `from_ms`, `to_ms` | Only the segments in this range, for JSON and the exports. A ranged JSON view keeps the whole transcript's segment ids, `speakers` and `stats` |
| `speakers` | Exports: show speaker labels. Default: when the transcript has speakers |
| `timestamps` | Text export: `false` drops the times |
| `max_cue_ms` | Subtitles: longest cue, 1000 to 60000, default 7000 |
| `max_line_chars` | Subtitles: longest cue in characters, 20 to 200, default 84; a cue longer than half of it is shown on two lines |

The full JSON document is streamed as stored, with `Content-Length`. Views and exports are
rendered on request: a transcript above `TRANSCRIPT_RENDER_MAX_MB` (64 MB of JSON by default)
answers `413 too_large` for them, and too many renderings at once answer `503 busy` with
`Retry-After: 1`.

## Exports

The exports carry the text, times and speakers only: no language, confidence, words, stages or
warnings. They are UTF-8 (`text/vtt`, `application/x-subrip`, `text/plain`). Cues are split
between words when word times exist (a cue before a pause ends 500 ms after its last word), and
by the share of the text otherwise; text without spaces is cut only between graphemes. `&`, `<`
and `>` become entities, and in SRT `{\` is escaped too, so no styling tags are interpreted.

The example above as WebVTT (`?format=vtt`):

```text
WEBVTT

00:00:00.420 --> 00:00:03.100
<v Speaker 1>Good morning, everyone.</v>

00:00:03.600 --> 00:00:05.800
<v Speaker 2>Hi. Shall we start with the roadmap?</v>

00:00:06.200 --> 00:00:08.800
<v Speaker 1>Yes, the roadmap first.</v>
```

As SubRip (`?format=srt`), with the speaker on every cue:

```text
1
00:00:00,420 --> 00:00:03,100
Speaker 1: Good morning, everyone.

2
00:00:03,600 --> 00:00:05,800
Speaker 2: Hi. Shall we start with the roadmap?

3
00:00:06,200 --> 00:00:08,800
Speaker 1: Yes, the roadmap first.
```

As text (`?format=txt`), one paragraph per speaker turn:

```text
[00:00:00] Speaker 1: Good morning, everyone.

[00:00:03] Speaker 2: Hi. Shall we start with the roadmap?

[00:00:06] Speaker 1: Yes, the roadmap first.
```

Without speakers, the time stands on its own line before each paragraph.

## What's next

- [Following a job](polling.md)
- [API reference](../api-reference.md): the `Transcript` schema in full.
