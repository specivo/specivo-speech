# Licences of dependencies

Specivo Speech is licensed under the Apache License 2.0. Its Python dependencies must stay
compatible with that and with how companies use the service, so every locked dependency's
licence is recorded and checked. Two files hold it:

- `scripts/licences.toml`: the SPDX expression of every package in `uv.lock`, the allowlist,
  the named exceptions, and the notes on native libraries and image components.
- `THIRD-PARTY-NOTICES.md`: generated from `uv.lock` and that file; lists every package with its
  version, licence and the extras that install it, and the components of the images that are
  not Python packages (ffmpeg, the base system, NVIDIA's libraries).

## The check

```sh
make licence-check          # the check and "THIRD-PARTY-NOTICES.md is current"; part of make lint
make third-party-notices    # rewrite THIRD-PARTY-NOTICES.md
```

`scripts/third_party.py check` reads `uv.lock` and `scripts/licences.toml`, and needs no
network. Everything it checks from those two files, and the generated notices, is the same on
every machine. The last check below compares the packages the environment installed, so it covers
only those: the CI lint job's Linux set is the reference. It fails when:

- a package in `uv.lock` has no licence recorded, or a recorded package is no longer locked;
- a licence is not allowed (below) and no exception names the package with exactly that
  expression;
- an exception names a package that is not locked, or a package is recorded twice;
- an installed package at the locked version declares a `License-Expression` in its metadata
  other than the recorded one (the recorded one may add licences of bundled native code with
  `AND`): its licence changed on an upgrade.

The CI lint job runs the same two commands, so a pull request that adds a dependency without a
reviewed licence, or forgets to regenerate the notices, fails.

## The allowlist

An expression passes when every licence joined by `AND` is allowed, and one side of each `OR`.

| Family | SPDX ids |
|---|---|
| MIT | `MIT`, `MIT-CMU` |
| BSD | `BSD-2-Clause`, `BSD-3-Clause`, `0BSD` |
| Apache | `Apache-2.0` |
| ISC | `ISC` |
| PSF | `PSF-2.0`, `Python-2.0`, `CNRI-Python`, `LicenseRef-Matplotlib` (matplotlib's licence agreement, a PSF-2.0 text with the name changed) |
| MPL | `MPL-2.0` |
| Permissive | `Unlicense`, `CC0-1.0`, `Zlib` |

Anything else, in particular every GPL, AGPL and LGPL licence, the SSPL, non-commercial and
proprietary licences, needs a named exception.

## Exceptions

Each exception lists its packages one by one with the exact expression it allows and the reason.
When a package's recorded licence changes, its exception stops applying and the check fails
until someone reviews it again.

| Packages | Licence | Why it is acceptable |
|---|---|---|
| `psycopg`, `psycopg-binary` | `LGPL-3.0-only` | The PostgreSQL driver, used unmodified as a separate package |
| `av` (PyAV) | `BSD-3-Clause AND LGPL-3.0-or-later AND GPL-2.0-or-later` | A dependency of faster-whisper; its wheels bundle FFmpeg libraries (LGPL, used unmodified) and libx264 and libx265 (GPL). The images distribute the GPL libraries in binary form, so `NOTICE` points to their source. Kept in 0.3.0, whose images already carry a GPL ffmpeg; to be reviewed with the LGPL-only media build |
| `soundfile` | `BSD-3-Clause AND LGPL-2.1-or-later` | Its wheels bundle libsndfile (LGPL), used unmodified |
| the `nvidia-*` CUDA packages | `LicenseRef-NVIDIA-Proprietary` | CUDA libraries of torch's CUDA wheels, only in the `daemon` extra (the `cuda` image), redistributable under NVIDIA's terms |

LGPL packages are acceptable only for unmodified use: we do not patch them or link them
statically, so a user can replace them. A GPL component (PyAV's x264 and x265) is not covered by
that argument: it is accepted only by an explicit decision, with its source offer in `NOTICE`.

## Adding or upgrading a dependency

1. Add it to `pyproject.toml` and run `uv lock`.
2. `make licence-check` names each new package that has no licence recorded.
3. Read its licence in the package itself: the metadata (`License-Expression`, else `License` and
   the classifiers) and the licence files in
   `.venv/lib/python3.13/site-packages/<name>-<version>.dist-info/`. For a package your
   environment does not install (another platform or extra), read the release's page on PyPI.
   Metadata is often vague ("BSD"): the licence file decides.
4. Record the SPDX expression under `[packages]` in `scripts/licences.toml`, including licences
   of native libraries the wheel bundles when they are not on the allowlist.
5. If it is not allowed: prefer another package. An exception needs a reason a reviewer accepts
   (unmodified use of an LGPL library, a platform runtime that cannot be replaced).
6. `make third-party-notices`, then commit `uv.lock`, `scripts/licences.toml` and
   `THIRD-PARTY-NOTICES.md` together.

## What the check does not cover

- **Native code inside wheels** beyond what is recorded: wheels carry compiled libraries whose
  licences are in their own licence files. The known copyleft ones (PyAV's FFmpeg and codecs,
  libsndfile, the GCC runtime libraries) are listed in `THIRD-PARTY-NOTICES.md`.
- **System packages of the images** (ffmpeg and the Debian base): listed in
  `THIRD-PARTY-NOTICES.md` and `NOTICE`; the image SBOM of each release (see
  [Security scanning](security-scanning.md)) lists every one with its licence.
- **Model weights**: not software dependencies; the catalogue records their licences and
  `models install` asks for consent to non-commercial and unknown ones (`MODELS.md`).

This is an engineering control, not legal advice.
