# Supply chain

What runs in a deployment is the service's code, its locked dependencies, the base image, and
the models. Models are covered on [Models and the overlay](models.md); this page covers the
rest: how dependencies are pinned, how their licences are checked, the Trivy gate a release must pass, and the signed SBOMs that
let you check what a release contains.

## Pinned inputs

- **Dependencies** are locked in `uv.lock` with hashes, and the images install from the lock.
- **Base images** (`python:3.13-slim`, the `uv` image) are pinned by digest in the
  `Dockerfile`, so a rebuild gets the same bytes.
- **No model weights** and **no tokens** go into an image: nothing is downloaded at build time,
  and no secret is a build argument.
- **CI tools** that are downloaded (Trivy, oasdiff) are pinned to a version, and the oasdiff
  archive to a SHA-256.
- **GitHub Actions** are pinned to full commit SHAs.
- **Checked on every change** (added in 0.3.0): `make supply-chain`, part of `make lint` and the
  CI lint job, runs `scripts/check_supply_chain.py` (every registry distribution in `uv.lock` has
  a sha256, git sources are pinned to a full commit, every `uses:` of a workflow is a 40-hex SHA,
  every base image and `*_IMAGE` argument of the `Dockerfile` is pinned by digest) and
  `uv lock --check` (the lock matches `pyproject.toml`).
- **The built image** is scanned weekly as well (Trivy, report-only, the `image` job of
  `trivy.yml`), besides the release's blocking gate.

## Licences and notices

Added in 0.3.0. What a deployment runs must stay usable under the project's Apache-2.0 licence,
so the licences are checked like the pins:

- **Every locked dependency's licence is recorded** (`scripts/licences.toml`, as an SPDX
  expression) and checked by `make licence-check`, part of `make lint` and the CI lint job. A
  package without a recorded licence, or with one outside the allowlist (MIT, BSD, Apache-2.0,
  ISC, MPL-2.0, the Python licences, Unlicense, CC0-1.0 and Zlib) and no named exception,
  fails the check. The exceptions are named per package: psycopg (LGPL-3.0), PyAV (its bundled
  FFmpeg libraries are LGPL, its bundled x264 and x265 are GPL), soundfile (the bundled
  libsndfile, LGPL-2.1), and NVIDIA's CUDA packages (proprietary, redistributable; only in the
  `cuda` image).
- **`THIRD-PARTY-NOTICES.md`** is generated from the lock and that file, and the check fails
  when it is stale. It lists every locked package with its version, licence and the extras that
  install it, the native libraries bundled in wheels, and the image components that are not
  Python packages.
- **`NOTICE`** states the terms that reach beyond Apache-2.0: the images run Debian's ffmpeg, a
  GPL-2.0-or-later build, as a separate program, and PyAV's wheels bundle the GPL x264 and x265
  libraries.
- **Every image carries the notices**: `LICENSE`, `NOTICE`, `THIRD-PARTY-NOTICES.md` and
  `MODELS.md` in `/usr/share/doc/specivo-speech/`. The Python package carries `LICENSE` and
  `NOTICE`.
- **Model weights** are not dependencies: each model's licence is in the catalogue and
  `MODELS.md`, and a model whose licence could not be verified is `experimental`
  ([Models](../operators/models.md)).
- **Contributions** carry a Developer Certificate of Origin sign-off: a check on every pull
  request fails when a commit has no `Signed-off-by` line (`CONTRIBUTING.md`).

The details, the allowlist and how to add a dependency are in
[Licences of dependencies](../development/licences.md).

## The release workflow

A release is a tag `vX.Y.Z` (or `vX.Y.Z-suffix` for a pre-release) whose version is the one in
`pyproject.toml`. The workflow `.github/workflows/release.yml` runs on the tag:

```mermaid
flowchart TD
  T["Tag vX.Y.Z"] --> TC{"Tag matches<br/>pyproject version?"}
  TC -- no --> STOP["Stop before any build"]
  TC -- yes --> CI["Full CI: lint, types,<br/>import rules, tests,<br/>OpenAPI compatibility"]
  CI --> TR["Trivy repository gate:<br/>lockfile, Dockerfile, secrets"]
  TR --> IMG["Build api and cpu images<br/>(loaded, not pushed)"]
  IMG --> TI["Trivy image gate"]
  TI --> SB["CycloneDX SBOMs:<br/>source and each image"]
  SB --> SG["Keyless cosign signature<br/>of every SBOM"]
  SG --> PR["Build provenance<br/>attestation"]
  PR --> REL["GitHub release with SBOMs,<br/>signature bundles and<br/>verification steps"]
  TR -- "HIGH/CRITICAL with a fix" --> FAIL["Release stops"]
  TI -- "HIGH/CRITICAL with a fix" --> FAIL
```

- **The Trivy gate** blocks the release on any HIGH or CRITICAL vulnerability that has a fixed
  version, in the lockfile, the `Dockerfile` or the built `api` and `cpu` images. Accepted
  findings are listed in `.trivyignore`, each with a reason and an expiry date; the gate is
  never widened. A failed gate means a new tag after the fix, not a re-created one.
- **SBOMs** in CycloneDX format are written for the source tree and lockfile and for each
  gated image, named `specivo-speech-X.Y.Z-source.cdx.json` and
  `specivo-speech-X.Y.Z-TARGET.cdx.json`.
- **Signatures**: every SBOM is signed with cosign, keyless, through GitHub's OIDC identity of
  the release workflow at the tag. The bundle is `FILE.sigstore.json`.
- **Provenance**: `actions/attest-build-provenance` attests the SBOM files.
- **The API contract** is checked too: CI compares `schemas/openapi-v1.json` with the
  document at the previous release tag and fails on any breaking change or removal, so `/v1`
  only grows.

Between releases, Trivy also scans the repository on every push to `main`, on pull requests
and weekly, and reports to the repository's code scanning.

**No container images are published yet.** The release builds and gates the images and
publishes their SBOMs, but pushes nothing to a registry. Build the images from the tagged
source; the image SBOMs describe what the release workflow built from the same commit.

## Verifying a release

The release notes name the commit the release was built from. With an SBOM file from the
release (`FILE`), its version (`X.Y.Z`) and that commit (`COMMIT`):

```bash
# The SBOM was signed by this repository's release workflow, at the tag, from that commit.
cosign verify-blob --bundle FILE.sigstore.json \
  --certificate-identity "https://github.com/specivo/specivo-speech/.github/workflows/release.yml@refs/tags/vX.Y.Z" \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-github-workflow-sha COMMIT \
  FILE

# The SBOM has build provenance from the release workflow at the tag.
gh attestation verify FILE --repo specivo/specivo-speech \
  --signer-workflow specivo/specivo-speech/.github/workflows/release.yml \
  --source-ref refs/tags/vX.Y.Z

# Read the SBOM: components and their licences, offline.
trivy sbom FILE
```

`cosign verify-blob` succeeds only when the signature, the certificate, the identity and the
commit all match. Keep the commit check: without it, a tag re-created on another commit would
pass.

## For maintainers

The details of the scans, the `.trivyignore` conventions, what to do when the gate fails, the
API compatibility check and the switched-off image publishing are in
[Security scanning](../development/security-scanning.md).

## What's next

- [Security model](index.md): the overview.
- [Deployment profiles](../operators/deployment-profiles.md): building the images.
