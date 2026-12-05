# Security scanning with Trivy

[Trivy](https://trivy.dev/) scans the repository in GitHub Actions. The Trivy version is
pinned as `TRIVY_VERSION` in each workflow (`trivy.yml`, `release.yml`); use the same
version locally when you need the output to match CI.

| Workflow | When | What | Blocks? |
|---|---|---|---|
| `trivy.yml`, job `repository` | push to `main`, pull requests, weekly, manual | `uv.lock` (vulnerabilities), the `Dockerfile` (misconfigurations), the committed tree (secrets) | No. Results go to the Security tab (code scanning, category `trivy-fs`) |
| `release.yml`, job `trivy-repo` | release tag | the same scan, HIGH and CRITICAL with a fixed version | **Yes**: the release stops |
| `release.yml`, job `build-images` | release tag | the built `api` and `cpu` images (release gate), then their SBOM | **Yes**: nothing is signed or released |

Shared settings (skipped directories and files) are in `trivy.yaml` at the repo root,
which Trivy reads automatically when run from there.

## Release

A release is a tag `vX.Y.Z` or `vX.Y.Z-suffix` (for example `v0.1.0`, `v0.2.0-rc.1`)
whose `X.Y.Z` is the `version` in `pyproject.toml`. `release.yml` runs on the tag and
does this, in order:

1. **Tag check** (`scripts/check_release_tag.sh`): any other tag, or a tag whose version
   differs from `pyproject.toml`, stops the run before anything is built.
2. **Full CI**: `ci.yml`, including the OpenAPI compatibility check (see below).
3. **Repository gate**: Trivy on the tree, the lockfile and the Dockerfile.
4. **Image gate** (`api` and `cpu`; `cuda` is not gated): the image is built for
   linux/amd64 and loaded into the runner. Nothing is pushed. The gate is
   `trivy image --config trivy.yaml --scanners vuln --severity HIGH,CRITICAL --ignore-unfixed --exit-code 1 IMAGE`,
   the command of `make trivy-image`. Then the image's CycloneDX SBOM is written.
5. **Source SBOM**: CycloneDX from the source tree and `uv.lock` (`trivy fs --scanners license`,
   inventory only).
6. **Signing**: every SBOM is signed as a blob with cosign, keyless (GitHub OIDC). The
   job checks that each bundle is well formed and that the signature verifies; users
   check the identity themselves (see "Verifying a release"). The bundle is written next to
   the file (`FILE.sigstore.json`).
7. **Provenance**: `actions/attest-build-provenance` attests the SBOM files.
8. **GitHub release**: created for the tag with the SBOMs, the signature bundles and a
   "Verify this release" section. A `-suffix` tag becomes a pre-release.

Each SBOM is named `specivo-speech-X.Y.Z-source.cdx.json` (the source) and
`specivo-speech-X.Y.Z-TARGET.cdx.json` (the image of `TARGET`).

No container image is published with a release unless the publishing switch is on. See
"Publishing images (switched off)".

### Verifying a release

The release notes name the commit the release was built from (`COMMIT` below). Replace
`FILE` with an SBOM from the release, `X.Y.Z` with its version, `COMMIT` with that commit
and `OWNER/REPO` with the repository:

```bash
# The SBOM was signed by this repository's release workflow, run at the tag, from that commit.
cosign verify-blob --bundle FILE.sigstore.json \
  --certificate-identity "https://github.com/OWNER/REPO/.github/workflows/release.yml@refs/tags/vX.Y.Z" \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-github-workflow-sha COMMIT \
  FILE

# The SBOM has build provenance from the release workflow at the tag.
gh attestation verify FILE --repo OWNER/REPO \
  --signer-workflow OWNER/REPO/.github/workflows/release.yml --source-ref refs/tags/vX.Y.Z

# Read the SBOM: its components and their licences, offline.
trivy sbom FILE
```

`cosign verify-blob` exits 0 only when the signature, the certificate, the identity and
the commit match. `gh attestation verify` needs the GitHub CLI logged in or a token with
read access to the repository. Without `--certificate-github-workflow-sha` a re-created
tag on another commit would pass; keep the commit check.

## Running it locally

From the repo root:

```bash
make trivy-fs                 # what trivy.yml reports: trivy fs --scanners vuln,misconfig,secret .
make trivy-image              # local release gate for the cpu image
make trivy-image TARGET=api   # the same for the api (or cuda) image
```

`make trivy-image` builds the chosen target for linux/amd64 as
`specivo-speech-release-scan:local` and runs the gate command above on that image
(Trivy reads `trivy.yaml` from the repo root by itself). It fails on HIGH or CRITICAL vulnerabilities **that have a fixed
version** (`--ignore-unfixed`): a Debian package with no fix upstream has nothing to
upgrade to. The `cpu` and `cuda` images are large (torch); the build takes a while the
first time.

Only `pyproject.toml`, `uv.lock`, `README.md`, `LICENSE` and `src/` enter the build
context (`.dockerignore`), so a local `.env` never reaches an image.

## When the release gate fails

The gate stops the release before anything is signed or released. Fix the finding on the
branch and tag a **new** version (or a new pre-release suffix). Do not delete and re-create
a tag: a tag must always name the commit it was released from.
For each finding:

1. **A Python package** (Type `python-pkg`): upgrade it in `uv.lock`
   (`uv lock --upgrade-package NAME`), run the tests, and build again. Fixes in
   transitive dependencies are handled the same way.
2. **A Debian package** (Type `debian`): the Dockerfile runs `apt-get upgrade`,
   so a fix that Debian has published is picked up by rebuilding without cache
   (`docker buildx build --no-cache ...`). Bump the base image if the fix is in a
   newer Debian release.
3. **No fix can ship now** (the fixed version breaks the service, or the
   vulnerable code is unreachable): accept it in `.trivyignore` (see below).
4. **Python outside the virtualenv** (Trivy's `Python` target, not under
   `/opt/venv`): the runtime images remove the base image's pip, whose vendored
   copies of msgpack, urllib3 and pkg_resources (setuptools) trail their fixes. Nothing
   else in the image installs Python packages outside `/opt/venv`; a finding there means
   something new does.
5. **The repository gate** (`trivy-repo`): a fixable finding in `uv.lock`, the
   Dockerfile or a committed file. A secret that was committed is a leak: rotate it first,
   then remove it from the tree. Do not accept a secret in `.trivyignore`.

### `.trivyignore` conventions

`.trivyignore` at the repo root is read by every Trivy scan (CI, `make`, the release
gate). Each accepted finding:

- has a comment above it with the **reason** (why it does not apply here, or why no fix
  can ship) and what would remove the entry (a version, a base image bump);
- has an **`exp:` date** after which the entry stops applying and the finding comes back
  (at most about a year out, so each entry is looked at again);
- is reviewed like any other change.

```text
# somepkg: affects the XML exporter only, which this service doesn't use.
# The fixed release needs a newer Python; revisit with the base image bump.
CVE-2026-00000 exp:2027-01-31
```

Never widen the gate (`--severity`, `--exit-code`, `--ignore-unfixed`) to get a release
out. The entries in force, each with its reason, are in `.trivyignore`.

### Model files: the trust model behind the accepted entries

The accepted torch and transformers findings are about crafted model files. They hold
because every model file the service loads is chosen by the operator: the built-in
catalogue pins each file by sha256, and only the operator's catalogue overlay
(`MODELS_OVERLAY_DIR`) can add or change an entry. The service checks this at start
instead of assuming it (`core/operator_only.py`). It refuses `MODELS_OVERLAY_DIR` and
`MODELS_DIR` when the directory, anything in it, or a directory on the path to it:

- belongs to an account other than the one the service runs as or root;
- can be written by its group or by others (a parent with the sticky bit, like `/tmp`,
  may be);
- holds a symbolic link whose target is outside the directory (links inside it, such as
  the Hugging Face cache's, are accepted).

The error names the paths and the fix: `chown -R` to the service's account (uid 10005 in
the images) or `root:root`, then `chmod -R go-w`. If an entry's reason in `.trivyignore`
depends on this check, keep the two in step.

What the check cannot see, and the operator must keep in order:

- **Every process of the service's account counts as the operator.** Prefer `root:root`
  for the overlay and for a models directory the workers only read; keep uid 10005 as
  the owner only where `models install` writes, and mount the directory read-only
  (`:ro`) into the API and the workers.
- **Host paths.** In a container the check sees the mount, not the host directories
  above it, nor which host account uid 10005 is. Keep the host directory's parents
  writable only by root and the operator.
- **Writers that mode bits do not show:** macOS and NFSv4 ACLs, and network mounts
  (CIFS, NFS) whose `uid=` / `file_mode=` options show owners and modes other than the
  server's. (A Linux POSIX ACL that grants write shows as the group write bit and is
  refused.)

## SBOM of a local image

```bash
make sbom                                   # specivo/specivo-speech:<VERSION>-cpu
make sbom TARGET=api                        # specivo/specivo-speech:<VERSION>-api
make sbom IMAGE=specivo-speech-release-scan:local
```

Writes `specivo-speech-<VERSION>-<TARGET>.cdx.json` (CycloneDX, `--scanners
license`, so inventory only, no vulnerability data). `VERSION` is read from
`pyproject.toml`. The file is not signed. Generated `*.cdx.json` and `*.sarif`
files are gitignored.

## API compatibility (oasdiff)

`schemas/openapi-v1.json` is the contract of `/v1`. Inside `/v1` fields, endpoints and
values are only added. `make openapi-compat` compares the document in the working tree
with the one at the last release tag, with `scripts/openapi_compat.sh`. The `ci.yml` job
`openapi-compat` (also run by the release) runs the same script, so the local check and
CI cannot drift:

- `oasdiff breaking --fail-on ERR` fails on the changes oasdiff rates as breaking;
- a second step fails on any removal in `oasdiff diff -f json` (a removed path, operation,
  parameter, property or enum value). `breaking` rates removing an optional response
  property as informational only, so this step is needed.

The base is the tag found by `git describe --match 'v[0-9]*'` from the parent commit
(`OPENAPI_BASE=vX.Y.Z` picks another one; it must hold the document). On a tagged
release commit the base is the tag before it, as in CI. With no earlier tag (the first release), or a
tag without the document, the check skips. The removal scan covers the `paths` part of the
diff (operations, parameters, responses, properties, enum values); removals from a
`required` list are compatible and not counted. A refactor that renames a schema without
changing the wire contract is not counted either.

oasdiff is pinned in `scripts/oasdiff.pin` (`OASDIFF_VERSION`), and CI checks its archive
against the SHA-256 written there (copied from the release's `checksums.txt`, so a replaced
release fails). Install that version locally (for example from the oasdiff releases page,
or `brew install oasdiff` when Homebrew has it); `jq` is needed too.

```bash
make openapi-compat                      # against the last release tag
make openapi-compat OPENAPI_BASE=v0.1.0  # against another tag
```

`make lint` runs it as its last step. On a developer machine the target never blocks for a
missing tool: without oasdiff or jq, or without an earlier tag, it prints why it skipped
and exits 0, and another oasdiff version than the pinned one gives a warning. In CI
(`--ci`) a missing oasdiff or jq, or another oasdiff version, fails the job. Run it on every branch that touches
`/v1` (routes, request or response models, the document).

## Publishing images (switched off)

No container image is published for now: no push to any registry, no image signature,
no rescan of a published image. The release still builds the images, gates them, and
writes their SBOMs.

The publishing path is the job `publish-images` in `release.yml`. It runs only when the
repository variable **`SPECIVO_SPEECH_PUBLISH_IMAGES`** is `true` (Settings, Secrets and
variables, Actions, Variables). The default is unset, so the job is skipped. When it runs,
for each of `api` and `cpu`, in the `release` environment (with its required reviewers):

1. builds each platform (linux/amd64, then linux/arm64) loaded into the runner and gates
   it with the same Trivy command as the release gate;
2. pushes the image for both platforms to `ghcr.io/OWNER/REPO` by digest, with the
   workflow's own token (`packages: write`);
3. gates the pushed digest. The index is rebuilt for the push, so its bytes can differ from
   the loaded images (apt upgrades run at build time); this gate covers that. The Trivy
   gate on an index scans the amd64 manifest unless told otherwise, so the arm64 check is
   the one before the push;
4. signs the digest with cosign, keyless;
5. tags the signed digest with the tag's version, `X.Y.Z-TARGET` (`X.Y.Z-suffix-TARGET` for
   a pre-release, so it never overwrites the final version's tag); the `cpu` image also gets
   the bare `X.Y.Z` for a final release only.

The release job waits for it when it runs, and the release notes then name the image tags.
To turn it on later: create the `release` environment with required reviewers, set the
variable, push a release tag. **Follow-ups before the first published image:** the SBOM of
the pushed digest (`trivy image` on `ghcr.io/...@digest`, attached to the release), an
image-signature verification line in "Verifying a release", the weekly rescan of the
published image as a scheduled job in `trivy.yml`, and a Docker Hub copy if wanted. The job
has not run on a real tag yet.

## Settings the repository owner sets up before the first tag

- **Actions permissions**: the workflows need `id-token: write` and `attestations: write`
  for their jobs; the workflow grants them itself, so no setting is needed beyond the default.
- **Tag ruleset**: protect tags `v*` (Settings, Rules, Rulesets): only the owner can create
  them, and deletion and updates (force moves) are blocked, not only creation. A release is
  only as trustworthy as the tag it names.
- **Branch of the tagged commit**: the workflow does not check which branch a tag is on.
  Tag only commits from the reviewed release branch.
- **Pre-release tags**: `pyproject.toml` must already hold the tag's `X.Y.Z` (the check
  compares it exactly), so an `-rc` tag is cut from a commit whose package version is the
  final one.
- **Environment**: the release as built needs none. Create a `release` environment with
  required reviewers before the image publishing is switched on.
- **Repository variable**: `SPECIVO_SPEECH_PUBLISH_IMAGES` stays unset until images are
  published.

## Reading the weekly report

Findings from `trivy.yml` appear under Security → Code scanning. They don't
fail any check. A HIGH or CRITICAL finding with a fixed version there means the
release gate fails on it too; fix it before tagging a release.
