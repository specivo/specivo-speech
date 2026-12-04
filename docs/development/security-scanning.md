# Security scanning with Trivy

[Trivy](https://trivy.dev/) scans the repository in a GitHub Actions workflow:

| Workflow | When | What | Blocks? |
|---|---|---|---|
| `trivy.yml`, job `repository` | push to `main`, pull requests, weekly, manual | `uv.lock` (vulnerabilities), the `Dockerfile` (misconfigurations), the committed tree (secrets) | No. Results go to the Security tab (code scanning, category `trivy-fs`) |

Shared settings (skipped directories and files) are in `trivy.yaml` at the repo
root, which Trivy reads automatically when run from there. The Trivy version is
pinned as `TRIVY_VERSION` in the workflow; use the same version locally when you
need the output to match CI.

The release gate (a blocking image scan before anything is pushed), the signed
SBOM and the image signatures come with the release workflow, which is not built
yet. Until then, the local commands below are the gate.

## Running it locally

From the repo root:

```bash
make trivy-fs                 # what trivy.yml reports: trivy fs --scanners vuln,misconfig,secret .
make trivy-image              # local release gate for the cpu image
make trivy-image TARGET=api   # the same for the api (or cuda) image
```

`make trivy-image` builds the chosen target for linux/amd64 as
`specivo-speech-release-scan:local` and runs

```bash
trivy image --scanners vuln --severity HIGH,CRITICAL --ignore-unfixed \
  --exit-code 1 specivo-speech-release-scan:local
```

It fails on HIGH or CRITICAL vulnerabilities **that have a fixed version**
(`--ignore-unfixed`): a Debian package with no fix upstream has nothing to
upgrade to. The `cpu` and `cuda` images are large (torch); the build takes a
while the first time.

Only `pyproject.toml`, `uv.lock`, `README.md`, `LICENSE` and `src/` enter the
build context (`.dockerignore`), so a local `.env` never reaches an image.

## When the gate fails

For each finding:

1. **A Python package** (Type `python-pkg`): upgrade it in `uv.lock`
   (`uv lock --upgrade-package NAME`), run the tests, and build again. Fixes in
   transitive dependencies are handled the same way.
2. **A Debian package** (Type `debian`): the Dockerfile runs `apt-get upgrade`,
   so a fix that Debian has published is picked up by rebuilding without cache
   (`docker buildx build --no-cache ...`). Bump the base image if the fix is in a
   newer Debian release.
3. **No fix can ship now** (the fixed version breaks the service, or the
   vulnerable code is unreachable): accept it in `.trivyignore` at the repo root,
   with a reason and an expiry date, and get that change reviewed like any other:

   ```text
   # somepkg: affects the XML exporter only, which this service doesn't use.
   # The fixed release needs a newer Python; revisit with the base image bump.
   CVE-2026-00000 exp:2027-01-31
   ```

   After the `exp:` date the entry stops applying and the finding comes back.
   The entries in force, each with its reason, are in `.trivyignore`.
4. **Python outside the virtualenv** (Trivy's `Python` target, not under
   `/opt/venv`): the runtime images remove the base image's pip, whose vendored
   copies of msgpack, urllib3 and pkg_resources (setuptools) trail their fixes. Nothing else in
   the image installs Python packages outside `/opt/venv`; a finding there means
   something new does.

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

## Reading the weekly report

Findings from `trivy.yml` appear under Security → Code scanning. They don't
fail any check. A HIGH or CRITICAL finding with a fixed version there means the
local gate fails on it too; fix it before building images for a release.
