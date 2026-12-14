# The data directory

Added in 0.3.0. Every compose example takes one variable, `SPEECH_DATA_DIR`, that decides where
the stored data lives on the host.

| `SPEECH_DATA_DIR` | What the services mount |
|---|---|
| unset (the default) | Named Docker volumes for blobs (and PostgreSQL's data, with the bundled PostgreSQL of `compose.postgres.yml`). The models directory is `./models` next to the compose file, as before |
| set | A fixed folder layout under that path, bind-mounted into every service that shares the data |

Remove `MODELS_HOST_DIR` from a `.env` copied from an older `.env.example` (it set `./models`):
it wins over `SPEECH_DATA_DIR` for the models folder.

Set it in the `.env` next to the compose file, or in the shell. Use an absolute path, or one that
starts with `./` (relative to the compose file). A bare name such as `data` is read as a named
volume, not a folder (compose then stops with an undefined volume).

## Layout

| Folder | Mounted at | Used by | Examples |
|---|---|---|---|
| `$SPEECH_DATA_DIR/blobs` | `/data/blobs` | API, inference daemon, media worker, housekeeper (`BLOB_STORE=local`) | all |
| `$SPEECH_DATA_DIR/models` | `/models` | inference daemon and realtime worker (read-only), the one-off `models` service (read-write) | all |
| `$SPEECH_DATA_DIR/postgres` | `/var/lib/postgresql` | the bundled PostgreSQL container (`compose.postgres.yml`) | all, with that overlay |

The folders `blobs`, `models` and `postgres` are the whole layout. The scratch space of
the API, the CPU daemon and the media worker stays in named volumes (`api-scratch`,
`daemon-scratch`, `media-scratch`): they hold uploads on their way in and temporary audio, nothing
worth keeping or backing up. `MODELS_HOST_DIR` still overrides the models folder alone. With
`BLOB_STORE=s3` nothing is mounted at `/data/blobs`, and the `blobs` folder stays unused.

Every service that shares a kind of data mounts the same host folder, so the API, the daemon,
the media worker and the housekeeper all see the same blobs.

## Preparing the folder

The containers run as uid 10005. The folder must belong to that user, and the processes check
the models folder at start and refuse to run when others can write to it
([Production checklist](production.md#operator-only-directories)):

```sh
export SPEECH_DATA_DIR=/srv/speech
sudo mkdir -p "$SPEECH_DATA_DIR"/blobs "$SPEECH_DATA_DIR"/models
sudo chown -R 10005:10005 "$SPEECH_DATA_DIR"/blobs "$SPEECH_DATA_DIR"/models
sudo chmod -R go-w "$SPEECH_DATA_DIR"/blobs "$SPEECH_DATA_DIR"/models
```

Do not create `postgres` yourself: the `postgres` image sets the owner of its data folder at
its first start. A folder left by another PostgreSQL major version does not work; use a fresh
one per major version.

Check the result without starting anything:

```sh
docker compose config | grep -E 'source:|target: /(data/blobs|models|var/lib)'
```

## Moving existing volumes into the folder

From named volumes (unset) to a data directory, with the stack stopped. Docker prefixes volume
names with the compose project name (the directory name by default); list them with
`docker volume ls`.

```sh
docker compose down                      # keeps the volumes
export SPEECH_DATA_DIR=/srv/speech
sudo mkdir -p "$SPEECH_DATA_DIR"/blobs
# Blobs: copy the volume's contents, keeping owners and times.
docker run --rm -v PROJECT_blobs:/from:ro -v "$SPEECH_DATA_DIR"/blobs:/to \
    --user 0 alpine sh -c 'cp -a /from/. /to/'
# PostgreSQL (with the bundled database, compose.postgres.yml), only between the same major version:
sudo mkdir -p "$SPEECH_DATA_DIR"/postgres
docker run --rm -v PROJECT_postgres_data:/from:ro -v "$SPEECH_DATA_DIR"/postgres:/to \
    --user 0 alpine sh -c 'cp -a /from/. /to/'
sudo chown -R 10005:10005 "$SPEECH_DATA_DIR"/blobs
# The models folder was already a host folder: mv or cp it to $SPEECH_DATA_DIR/models.
docker compose up -d                     # with SPEECH_DATA_DIR set
```

Keep the volumes until the stack has run from the folder for a while, then remove them with
`docker volume rm`. Moving back is the same copy the other way, with `SPEECH_DATA_DIR` unset.
The `chown` of `postgres` is not needed: leave its owner as the copy made it.

## Changing a single mount: `compose.override.yml`

To put one kind of data elsewhere (the blobs on a large disk, the models on a fast one), keep
`SPEECH_DATA_DIR` for the rest and add a `compose.override.yml` next to the compose file.
Compose merges a service's mounts by their target path, so an override replaces exactly that
mount. Repeat it for every service that mounts the data (here the cpu-server example's):

```yaml
# compose.override.yml
services:
  speech-api:
    volumes:
      - /mnt/bulk/speech-blobs:/data/blobs
  speech-daemon:
    volumes:
      - /mnt/bulk/speech-blobs:/data/blobs
  speech-media:
    volumes:
      - /mnt/bulk/speech-blobs:/data/blobs
  speech-housekeeper:
    volumes:
      - /mnt/bulk/speech-blobs:/data/blobs
```

Compose reads `compose.override.yml` automatically when the command names no `-f`. Run
`docker compose config` and check that no service still mounts the old path. A service you
forget would write blobs the others cannot see, so every one of them has to be listed. The
service names are `api`, `daemon`, `media`, `housekeeper` in `gpu-vm` and `local`, and
`speech-` plus those in `cpu-server`.

## Backups

Back up the database and the blob store together; the rows point at the blobs
([Production checklist](production.md#database)). With the data directory that is one tree to
copy: `blobs` and, where it is a bind mount, `postgres` (stop PostgreSQL or use its own backup
tools for a consistent copy). `models` can be rebuilt with `models install`.

## What's next

- [Deployment profiles](deployment-profiles.md)
- [Blob storage](blob-storage.md)
