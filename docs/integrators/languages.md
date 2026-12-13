# Languages

Added in 0.2.0. How a request names its languages, how the service detects them, what happens
when a recording switches language, and what the transcript says when a stage has no model for
a language.

## Request options

| Field | Values | Meaning |
|---|---|---|
| `language` | `auto` or a code (`en`, `th`, `pt-BR`) | One language for the whole file, or detect it. Default: the tenant's default language, else `auto` |
| `language_candidates` | 1 to 5 codes | Added in 0.2.0. Candidates: detection may only answer with one of them. Implies detection, so `language` must be left out or `auto`. One candidate runs that language without detection |
| `code_switching` | `off` (default), `segments` | Added in 0.2.0. `off`: one language for the whole file. `segments`: the language of every chunk is detected and each chunk goes to the recogniser of its language. Implies detection |

Codes are compared by their primary subtag: `en-GB` is served by a model that lists `en`.

```sh
curl -s -H "Authorization: Bearer $SPEECH_KEY" -H "Content-Type: application/json" \
  -d '{"file_id": "FILE_ID", "language_candidates": ["en", "th"], "code_switching": "segments"}' \
  "$SPEECH_URL/v1/transcriptions"
```

Refused at submit with `422`:

| Code | When |
|---|---|
| `invalid_params` | `language_candidates` or `code_switching: segments` together with a `language` other than `auto`; more than 5 candidates |
| `unsupported_language` | A language or candidate that no installed recogniser covers (`details.supported` lists the codes that are), or a pinned recogniser that does not cover every candidate. |
| `language_detection_unavailable` | `language_candidates` or `code_switching: segments`, and no installed recogniser detects the language (among the candidates). A plain `language: auto` gets `unsupported_language` with `details.reason: detection_unavailable` instead, and on a deployment with a single installed language runs that language |
| `alignment_unavailable` | `word_timings: required` and a language the job may run in (each candidate, or every language detection may find) has no aligner |

`unsupported_language` for a language whose model the operator did install is the operator's to
solve: [An installed model is not offered](../operators/models.md#an-installed-model-is-not-offered).

## Detection

Detection is the `language_id` stage. Today a Whisper recogniser does it with its language head,
so a deployment with Whisper installed can detect without another model; the detector is the
recogniser the planner chooses for `auto` (or the pinned one). The recogniser is chosen after
detection: every language detection may answer with is routed on its own (a model of one
language before a multilingual one, the tier, `ROUTING_RULES`), so a Thai recording found by
detection can be recognised by a Thai model. The plan shows the routes under
`stages.recognition.models`, and the job's request under `models.recognition_by_language`.

**Whole file** (`code_switching: off`): up to three samples of speech (the longest chunk in each
third of the voiced time, so leading music or silence does not decide) are identified. The
language with the highest summed confidence wins, and the transcript's `language_id` stage lists
every language found with its share (`detected`). When the winner's share is under 0.6, the
warning `language_uncertain`; when two languages each have more than 0.3, also
`mixed_language_suspected`: resubmit with `code_switching: "segments"`.

**Per chunk** (`code_switching: segments`): every chunk is identified, then smoothed:

1. A chunk shorter than 3 s, or identified with a confidence under 0.5, takes the language of its
   longer neighbour that is neither (without one it keeps its own).
2. A single chunk in another language between two runs of one language keeps its own only when it
   is longer than 5 s and its confidence is above 0.8.
3. At most 3 languages per file: the ones with the least speech beyond that take their
   neighbours' language, with the warning `languages_merged`.

The thresholds are the operator's settings (`LANGUAGE_*`, [Settings](../operators/settings.md)).

## Code-switching: what to expect

- Chunks are cut at pauses. With `segments` they are joined only up to 10 s (instead of the
  recogniser's 30 s window), so a change of language falls between chunks more often.
- All chunks of one language are recognised in one pass before the next recogniser runs, so a
  worker loads each recogniser once per job. Each segment's `language` is the language of its
  chunk.
- **Switching inside a sentence is not split.** A Thai sentence with English product names goes to
  the Thai recogniser as a whole. A multilingual model usually writes the foreign words in their
  own script, a model of one language writes them by sound. A segment says the language it was
  routed to, never a language per word.

| Limit | Effect |
|---|---|
| Short interjections in another language | Absorbed by smoothing; recognised with the surrounding language's model |
| Closely related languages | Detection confuses them; give `language_candidates` or a fixed `language` |
| Cost | One detection pass, and one recogniser load per language; more, shorter chunks. A two-language file costs noticeably more than a one-language file on a small machine |
| Realtime recognition (`/v1/recognize`) | No detection stage and no code-switching: one language per call: no separate detection stage (a pinned Whisper model detects the language when none is given; the pinned model covering `language` answers) |

## When a language has no model for a stage

Every stage has a record in the transcript's `stages`, and every segment says how it got its word
timings.

| Situation | Stage record | Segments | Warning |
|---|---|---|---|
| No aligner for the job's one language, `word_timings: preferred` | `alignment`: `skipped`, `no_model` | `words: null`, `word_timings: unavailable` | `alignment_unavailable` |
| No aligner for some of the job's languages, `preferred` | `alignment`: `partial` (`skipped` when no segment was aligned), `reason: no_model`, `skipped_languages: ["th"]` | Those languages' segments: `words: null`, `word_timings: unavailable` | `word_timings_unavailable` with `language` and `segments` (their number) |
| Same, `word_timings: required` | | | Refused at submit with `alignment_unavailable` |
| The recogniser times words itself | `alignment` not run for its language | `word_timings: native` | None |
| Detection unsure | `language_id`: `detected` with shares | The winner's language | `language_uncertain` |
| Detection failed | `language_id`: `failed` | Recognised by the main recogniser, which detects the language itself | `language_id_failed` |

A client that only checks `status == "succeeded"` and ignores `warnings` still gets correct data:
what is missing is `null`, never invented.

## Text

- All text is Unicode NFC with single spaces. Control characters and bidirectional embedding,
  override and isolate marks are removed; zero-width joiners stay.
- `text` is the recogniser's display form; the service does not rewrite words, numbers or dates.
- Languages written without spaces (Chinese, Cantonese, Japanese): parts of a sentence joined
  across a chunk edge get no space between them. Thai, Lao, Khmer and Burmese keep a space between
  phrases. A `words[].w` is the unit the aligner gives (`word_unit` in
  `GET /v1/capabilities`); `stats.word_count` counts whitespace-separated tokens.
- Right-to-left text is stored in logical order.

## Coverage

`GET /v1/capabilities` answers `languages`: for each language the recognisers that cover it (in
routing order), its aligners, whether detection can answer with it (`language_id`), and the
`word_unit` (added in 0.2.0). `features.language_detection` (added in 0.2.0) says whether this
deployment can detect at all. The same table for the whole built-in catalogue is
[Language coverage](../operators/language-coverage.md).

## What's next

- [Transcript format](transcript-format.md)
- [Model routing](../architecture/model-routing.md)
