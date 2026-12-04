# Models and the overlay

A model file is code in disguise: several of the formats the engines load (PyTorch checkpoints
among them) can run code when they are read. The service therefore treats every model file as
part of the deployment's trusted code, and makes sure only the operator decides which files
those are.

```mermaid
flowchart LR
  CAT["Catalogue<br/>(package YAML + overlay)<br/>hub commit and sha256<br/>per file"] --> INS["specivo-speech models install<br/>download, verify sha256,<br/>convert, rename into place"]
  HUB["Model hub"] --> INS
  INS --> MD[("MODELS_DIR/&lt;id&gt;/<br/>installed.json")]
  MD -->|":ro mount, offline"| W["Workers load only<br/>installed models"]
  CHK["Start-up check:<br/>owner and mode of the<br/>directory, its contents<br/>and its parents"] -.-> MD
  CHK -.-> OV[("MODELS_OVERLAY_DIR")]
  OV --> CAT
```

## Pinned and verified

- Every artifact in the catalogue names a model hub repository **and a commit**, or a URL, with
  every file's size and sha256. Pins come from the hub's own API, never typed by hand.
- `specivo-speech models install` downloads the files, checks every sha256 and deletes a
  download that does not match, converts a model to CTranslate2 when the catalogue says so
  (offline, without the token), keeps only the pinned files, and moves the result into
  `MODELS_DIR/<id>/` with one rename, together with a manifest (`installed.json`). One install of
  a model runs at a time, and a failed move puts the old install back.
- `specivo-speech models verify` hashes the installed files again against the manifest and the
  catalogue.
- Gated models (`pyannote-community-1`) need the terms accepted on the hub, `--accept-terms ID`
  and a hub token in `HF_TOKEN` for that one command. The token is never stored, never passed to
  the conversion, and never a build argument of an image.

## Workers never download

- Only `models install` writes the models directory. Workers mount it read only
  (`MODELS_READ_ONLY=true` by default, a `:ro` mount in the compose examples), run with the hub
  libraries offline (`HF_HUB_OFFLINE=1`), and load only through the installed manifest. A model
  that is not installed fails with `model_not_installed`, naming the install command.
- Every library cache (Hugging Face, torch hub, NLTK) is pointed into the models directory
  before any ML library is imported, so nothing is read from or written to `~/.cache`. A test
  checks that loading a model writes nothing elsewhere and downloads nothing.
- The library telemetry the engines would send by default (pyannote metrics, hub telemetry) is
  switched off.
- Images carry no weights. A model enters a deployment only through `models install` or through
  the operator's own files in the models directory.

## Only the operator may change them

At start, every process that loads the catalogue overlay (`MODELS_OVERLAY_DIR`: the API, the
workers and `models`) and every process that loads or installs models (`MODELS_DIR`) checks
the directory. It refuses to start when the directory, anything in it, or any directory on the
path to it:

- belongs to an account other than the one the service runs as (uid 10005 in the images) or
  root;
- can be written by its group or by others (a *parent* with the sticky bit, such as `/tmp`, is
  accepted; inside the directory the sticky bit does not help);
- is a symbolic link inside the directory whose target, or final target, lies outside it.

Symbolic links on the way to the directory are followed and every hop is checked, including
each link's owner. Links inside the directory are allowed when they stay inside, the way the
Hugging Face cache links snapshots to blobs. A directory inside that can be entered but not
listed is refused.

The error names the setting, the directory, up to five offending paths and the fix:

```sh
sudo chown -R 10005:10005 DIR   # or root:root
sudo chmod -R go-w DIR
```

`models install` clears group and other write from its umask, so what it writes passes the
next start.

**Recommended ownership.** `root:root` with `go-w` for the overlay and for a models directory
the workers only read. Keep uid 10005 as the owner only where `models install` writes, and
mount the directory read only into the workers.

**What the check cannot see**, and the operator must keep in order:

- every process of the service's account counts as the operator;
- in a container, the host directories above the mount and which host account uid 10005 is;
- ACLs beyond the mode bits (macOS, NFSv4), and owners or modes that a network mount (CIFS,
  NFS) fakes. A Linux POSIX ACL that grants write shows as the group write bit and is refused.

## Licences

Each catalogue entry carries its licence, and a licence class `use` derived from the weights'
SPDX id: `commercial`, `non_commercial` (any `CC-BY-NC*`) or `unknown` (no id or any other id).
`models install` refuses `non_commercial` and `unknown` models unless the operator passes
`--accept-licence ID` for that model; the manifest records the acceptance. A model installed
without it is `unaccepted`: not loaded, not routed, and `verify` fails for it. `models list`,
`GET /v1/models` and `GET /v1/capabilities` show every model's licence.

## What is not built yet

Workers make the cheap check at start and with their heartbeat: the manifest matches the
catalogue entry (revision and pinned files) and every listed file is present with its size.
Hashing every file again is left to `models verify`, which the operator runs. A memory budget
that keeps a worker from advertising a model that cannot fit is not part of this release.

## What's next

- [Models](../operators/models.md) in the operator guide: installing and choosing models.
- [Supply chain](supply-chain.md): how the service's own code and dependencies are checked.
