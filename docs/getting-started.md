# Getting started

This page runs Specivo Speech on your machine with the development stack from the repository,
installs two small models, and transcribes a file. You need Docker with Compose, `make`, `curl`,
8 GB of memory and about 5 GB of disk for the images and models.

## 1. Start the stack

```sh
git clone https://github.com/specivo/specivo-speech.git
cd specivo-speech
make dev-up PROFILES="--profile daemon"
```

This builds the images and starts PostgreSQL, the API on `http://localhost:8037`, an inference
daemon, a media worker and the housekeeper, which sends webhooks and deletes expired data
(compose project `specivo-speech-dev`, every port bound to `127.0.0.1`). The API migrates the
database when it starts. Add `--profile realtime` to `PROFILES` for the [realtime worker](integrators/realtime.md) on port 8038; it needs its model
(`gigaam-v4-ctc` by default) installed as in step 2.

`make dev-up` also creates the models directory `deploy/local/models` and, on Linux, gives it
to uid 10005, the user the containers run as.

## 2. Install models

No model ships with the service. Install an English recogniser and its aligner with the
one-off `models` service, the only one allowed to write the models directory:

```sh
docker compose -p specivo-speech-dev -f deploy/local/compose.yml \
  -f deploy/local/compose.postgres.yml run --rm models install whisper-small wav2vec2-base-960h-en
```

The command downloads the pinned files, checks their sha256 and writes a manifest. The voice
activity model ships inside a library and needs no install. List the whole catalogue with
`run --rm models list`. The daemon registers the new models on its next heartbeat; then
`GET /v1/capabilities` shows them. One that is missing there may be too large for the daemon's
memory ([An installed model is not offered](operators/models.md#an-installed-model-is-not-offered)).

## 3. Get a key

```sh
make dev-key
export SPEECH_KEY=ssk_...    # the key it printed
export SPEECH_URL=http://localhost:8037
```

`make dev-key` creates a tenant `dev` and a key with the `admin` and `operator` scopes, for
development only. The key is printed once. On a computer that other people use too,
keep the key out of curl's arguments ([Authentication](integrators/authentication.md)).

## 4. Transcribe a file

Upload and submit in one call:

```sh
curl -s -H "Authorization: Bearer $SPEECH_KEY" \
  -F file=@meeting.m4a \
  -F 'options={"language": "en"};type=application/json' \
  "$SPEECH_URL/v1/transcriptions"
```

The answer is `202` with the job. Follow it until `status` is `succeeded`:

```sh
curl -s -H "Authorization: Bearer $SPEECH_KEY" "$SPEECH_URL/v1/jobs/JOB_ID"
```

Read the transcript as JSON or as subtitles:

```sh
curl -s -H "Authorization: Bearer $SPEECH_KEY" "$SPEECH_URL/v1/jobs/JOB_ID/transcript"
curl -s -H "Authorization: Bearer $SPEECH_KEY" "$SPEECH_URL/v1/jobs/JOB_ID/transcript?format=srt"
```

The first job takes longer: the daemon loads the models.

## 5. Look around

- `GET /v1/jobs/JOB_ID/events`: what happened to the job, step by step.
- `GET /v1/admin/status` (operator scope): the queue per pool and the live workers with their
  models.
- `docker compose -p specivo-speech-dev -f deploy/local/compose.yml -f deploy/local/compose.postgres.yml logs daemon media`: the
  workers' logs, which show ids and timings but never the text.

Stop the stack with `make dev-down`; the database and the models are kept.

## What's next

- [Using the API](integrators/index.md): every step with its options.
- [Architecture overview](architecture/index.md): what just happened inside.
- [Deployment profiles](operators/deployment-profiles.md): running it on a server.
