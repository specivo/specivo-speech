# Security policy

## Reporting a vulnerability

Please report security problems privately, not in a public issue, pull request or discussion.

Use GitHub's private vulnerability reporting:
**[Report a vulnerability](https://github.com/specivo/specivo-speech/security/advisories/new)**
(the repository's *Security* tab, *Report a vulnerability*). Only the maintainers see the report.

Include what you can of:

- the version (a release tag or a commit) and how it is deployed (which image or extras,
  which settings matter);
- what an attacker can do, and what they need first (a key with which scopes, network access,
  an uploaded file);
- steps or a small proof of concept. Use synthetic audio and data only: never send real
  recordings, transcripts, keys or other people's data.

What happens next:

- We confirm that we received the report, usually within a week.
- We investigate, keep you informed in the advisory, and agree on a disclosure date with you.
  We aim to publish a fix within 90 days of the report, sooner for problems that are easy to
  exploit.
- The fix is released as a new version with a GitHub security advisory. We credit you in the
  advisory unless you ask us not to.

The project is maintained by volunteers and has no bug bounty.

## Supported versions

Security fixes go into the newest release. The project is young (0.x): upgrade to the latest
release to receive fixes; older releases are not patched.

## Scope

In scope: the code in this repository, the `Dockerfile` and the compose examples in `deploy/`,
and the release artefacts (SBOMs and their signatures).

Out of scope, please report to the project concerned:

- vulnerabilities in a dependency (a Python package, ffmpeg, the base image) that do not depend
  on how Specivo Speech uses it;
- model weights and their behaviour (see `MODELS.md` for their publishers).

Findings from automated scanners are welcome when you have checked that they apply.

## Security model

How the service protects recordings, transcripts, keys and the host is described in the
[security model](docs/security/index.md), with the hardening checklist for operators in
[docs/operators/hardening.md](docs/operators/hardening.md).
