# Blob storage

Uploads, the prepared recognition audio, stage checkpoints and transcripts are blobs. The
database holds the rows that point at them. The blob store is either a local directory or an
S3-compatible bucket, chosen with `BLOB_STORE`. The settings are listed on
[Settings](settings.md#blob-store).

## Local directory or S3

| | `local` | `s3` |
|---|---|---|
| Where | `BLOB_LOCAL_DIR` (`/data/blobs` in the images) | `S3_BUCKET` on AWS or any S3-compatible server |
| Hosts | One: the API and every daemon mount the same directory | Any number |
| Scratch copies | The media worker copies the upload into `SCRATCH_DIR`; the inference workers read blobs in place | Both copy the blob they work on into `SCRATCH_DIR` |
| Encryption at rest | An encrypted volume | The store's server-side encryption |

Use S3 as soon as daemons run on more than one host. The compose examples use a named volume
`blobs` on `/data/blobs`. Each compose file has a commented S3 example.

With `local`, blob files are mode 0600. The API and the daemons must therefore run as the same
uid; the images use 10005 for every process. Unfinished writes go to `<BLOB_LOCAL_DIR>/.tmp/`
and are renamed into place.

## S3 example

```sh
BLOB_STORE=s3
S3_BUCKET=speech-blobs
S3_ENDPOINT_URL=https://s3.example.test   # empty for AWS
S3_REGION=us-east-1
S3_ADDRESSING_STYLE=path                  # virtual for AWS-style bucket host names
S3_ACCESS_KEY_ID=...
S3_SECRET_ACCESS_KEY=...
S3_KEY_PREFIX=speech/                     # optional, when the bucket is shared
```

- The bucket must exist. The service does not create it.
- Leave the two key settings empty to use boto3's own credential chain: `AWS_*` variables,
  shared credentials files, or an instance or pod role.
- `S3_CA_BUNDLE` names a CA file when a private certificate authority signed the endpoint's
  certificate. It reaches the containers that hold the S3 keys (the API, the inference daemon,
  the media worker and the housekeeper), so the file must be mounted into each of them.
- Uploads larger than one part (`S3_PART_SIZE_MB`, 16 MiB) go up as a multipart upload that is
  aborted on any error. The largest blob is 10,000 parts (about 156 GiB at 16 MiB).
- The media worker needs the endpoint on its network. Attach the endpoint, or a proxy that
  forwards only to it, to the media worker's database-only network.
- `GET /v1/files/{id}/content?redirect=true` answers with a presigned URL of at most 15
  minutes. That URL shows the client the endpoint host, the bucket name and the access key id
  (never the secret). If that is not acceptable, use a dedicated key or bucket, or tell clients
  not to ask for `redirect`.

## Key layout

The same in both stores. Keys hold only ids, never a client's file name, and all of a tenant's
data sits under one prefix:

| Key | What |
|---|---|
| `t/<tenant_id>/files/<file_id>/content` | An upload, or a recognition copy made from one |
| `t/<tenant_id>/files/<file_id>/content-<attempt_id>` | A file fetched by URL. Each attempt of a fetch writes under its own key; the file's row names the one that won |
| `t/<tenant_id>/transcripts/<transcript_id>.json.zst` | A transcript: zstd-compressed JSON, never changed once written |
| `t/<tenant_id>/work/<job_id>/<stage>.json` | A stage checkpoint, deleted when the job ends |

On S3 the object name is `S3_KEY_PREFIX` followed by the key.

## Order of writes and deletes

A blob is written before its database row is committed, and a delete removes the rows first,
then the blobs. A reader never sees a partial blob. If a blob cannot be removed, the request
still succeeds: the failure is logged and the sweep removes the blob later.

## The orphan sweep

A thread of the housekeeper (since 0.2.0; the daemons ran it before) removes blobs that no row
needs. Expired content is deleted by the retention sweep
([Retention and deletion](retention.md)); this sweep catches what is left behind. Only one
housekeeper of a deployment sweeps per interval (a run lease, [Run leases](database.md#run-leases)); the others skip that interval. The first run comes 60 s
after start, then every `BLOB_SWEEP_SECS` (3600). `0` turns it off.

A run deletes, once they are older than `BLOB_ORPHAN_GRACE_SECS` (24 hours):

- file blobs whose row is gone or `deleted`, or names another key (left by a fetch attempt that
  was cut off);
- transcript blobs whose row is gone, for example transcripts deleted with their job;
- checkpoint blobs whose job is no longer queued or running;
- unfinished writes: local `.tmp` files and open S3 multipart uploads under `<S3_KEY_PREFIX>t/`.
  The rest of a shared bucket is never touched.

It also logs, at WARNING, rows whose blob is missing, for example
`The blob of file <id> (tenant <id>) is missing`. It changes no row. A job whose input is
missing fails with `source_missing`.

Keys under `t/` that do not fit the layout are kept: the first is logged at WARNING, later ones
at DEBUG.

A run is bounded: at most `BLOB_SWEEP_BATCH` items of each kind and `BLOB_SWEEP_MAX_SECS`. The
next run continues where it stopped. The first store error ends a run. A run that did something
logs one summary line, `Blob sweep: N listed, N orphans deleted, ...`, which ends with
`ended early (...)` when the run stopped before the end.

**The grace period** must be longer than your longest upload plus the clock difference between
the hosts and the store, because an S3 multipart object is dated from the start of its upload.
The minimum is 3600 s; a lower value stops the processes at start.

## Scratch space

Each daemon works in `<SCRATCH_DIR>/<worker id>/`. The media worker always copies the upload
there, with either store, and writes the converted audio next to it. With S3, the inference
workers copy the recognition audio there too; with `local` they read it in place. Every copy is
deleted when its step ends, on errors too. When `SCRATCH_DIR` is empty, the base is
`specivo-speech-scratch` in the system's temporary directory.

- Size it for the largest upload, per running job. The media worker also needs room for the
  audio it writes; it checks the free space before it copies a file in, and again for what it will
  write once the file is probed, and retries later when there is too little.
- A daemon killed during a copy leaves its directory behind. At start, every daemon removes the
  directories of workers that are stopped, unknown or not seen for two job leases.
- The media worker's own job directories are private (mode 0700) and removed after each job.
  The compose examples give it a disk-backed volume, `media-scratch`, on `/data/scratch`. Do not
  use tmpfs for it: tmpfs counts against the container's memory limit.

### Uploads

The API spools an upload to the directory `TMPDIR` names while it arrives, then writes it to the
blob store. The compose examples point `TMPDIR` at a disk-backed volume, `api-scratch`, on
`/data/scratch`, and run the API with a read-only root (added in 0.4.0).

- **Size:** `MAX_CONCURRENT_UPLOADS` x `MAX_UPLOAD_BYTES` in the worst case, 8 x 2 GiB = 16 GiB
  with the defaults. With `BLOB_STORE=local` the blob store needs room for the stored copies
  besides. Memory is the wrong place for this: tmpfs counts against the container's memory limit.
- **When it is full**, the upload that finds no room gets 503 `busy` with `Retry-After` and the API
  logs an error. Its spooled part is freed at once, other requests go on, and the next try works
  when running uploads have ended. A full blob store directory (`BLOB_STORE=local`) answers the
  same.
- When `TMPDIR` is not a directory the API may write to, the API does not start and says so. A full
  one does not prevent the start. The API never falls back to another directory; `doctor` checks
  it (`upload_spool`).
- The spooled files have no name in the directory, so nothing is left after a crash and nothing
  needs to be backed up.

## Logs

Sweep and store logs carry ids, sizes and counts only: no file names and no content.

## What's next

- [Settings](settings.md#blob-store)
- [Production checklist](production.md)
