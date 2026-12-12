# Contributing to Specivo Speech

Thank you for helping. Bug reports, documentation fixes and code are all welcome.

- **Bugs and ideas:** open an issue. For a security problem, do not open an issue: follow
  [SECURITY.md](SECURITY.md).
- **Code:** open a pull request against the newest `release/*` branch if there is one, else
  `main`. Small, focused pull requests are reviewed fastest; for a larger change, open an issue
  first so we can agree on the approach.
- **Conduct:** everyone taking part follows the [code of conduct](CODE_OF_CONDUCT.md).

## Sign your commits (Developer Certificate of Origin)

Specivo Speech is licensed under the [Apache License 2.0](LICENSE). We do not ask for a
contributor licence agreement. Instead, every commit carries a sign-off: a line at the end of
the commit message that says you wrote the change, or otherwise have the right to submit it,
under the project's licence. The full text you agree to is the
[Developer Certificate of Origin 1.1](https://developercertificate.org/):

> Developer Certificate of Origin
> Version 1.1
>
> Copyright (C) 2004, 2006 The Linux Foundation and its contributors.
>
> Everyone is permitted to copy and distribute verbatim copies of this
> license document, but changing it is not allowed.
>
> Developer's Certificate of Origin 1.1
>
> By making a contribution to this project, I certify that:
>
> (a) The contribution was created in whole or in part by me and I
>     have the right to submit it under the open source license
>     indicated in the file; or
>
> (b) The contribution is based upon previous work that, to the best
>     of my knowledge, is covered under an appropriate open source
>     license and I have the right under that license to submit that
>     work with modifications, whether created in whole or in part
>     by me, under the same open source license (unless I am
>     permitted to submit under a different license), as indicated
>     in the file; or
>
> (c) The contribution was provided directly to me by some other
>     person who certified (a), (b) or (c) and I have not modified
>     it.
>
> (d) I understand and agree that this project and the contribution
>     are public and that a record of the contribution (including all
>     personal information I submit with it, including my sign-off) is
>     maintained indefinitely and may be redistributed consistent with
>     this project or the open source license(s) involved.

Git adds the line for you with `-s`:

```sh
git commit -s -m "fix(api): refuse an empty upload"
```

The commit message then ends with:

```text
Signed-off-by: Your Name <your.address@example.com>
```

The name and address come from `git config user.name` and `user.email`. A pseudonym you are
known by is fine; the address may be your GitHub `noreply` address.

**A check enforces it.** The `DCO` workflow fails a pull request in which any commit lacks a
`Signed-off-by:` line. To fix it:

```sh
git commit --amend -s --no-edit          # the last commit
git rebase --signoff origin/main         # every commit of the branch (use the branch you target)
git push --force-with-lease
```

## Development

Python 3.13 and [uv](https://docs.astral.sh/uv/); Docker for the test database. The commands
and the rules of the code base (layers, the store, the API contract, tests) are in
[AGENTS.md](AGENTS.md), which applies to people and coding agents alike.

```sh
make install       # the development environment in .venv
make test-db-up    # PostgreSQL and an S3 server for the tests
make test          # the test suite (ML libraries are mocked; no model is downloaded)
make lint          # ruff, ty, import-linter, generated files, supply chain, licences, /v1 compatibility
make test-db-down
```

`make compose-smoke-local` (and `compose-smoke-cpu-server`) starts a compose profile from scratch
with its own project and network names and no published host port, runs a transcript of a
synthetic recording (the models whisper-base and silero-vad-v6 are downloaded), stops and starts
it again, and then removes the stack, its volumes, its networks and the images it built. The base
images (python, postgres, alpine) stay in the local image store. See
[scripts/compose_smoke.py](scripts/compose_smoke.py). It builds images and needs Docker with
Compose 2.24.4 or newer.

Before you open a pull request:

- `make lint` and the tests your change can affect pass.
- New behaviour has tests; a bug fix has a test that failed before the fix.
- Commit messages follow [Conventional Commits](https://www.conventionalcommits.org/)
  (`feat:`, `fix:`, `docs:`, `refactor:`, `test:`, `build:`, `ci:`, `chore:`).
- Nothing private enters the history: no secrets, real environment files, host names, IP
  addresses, local paths or personal data. Test data is synthetic, English and neutral, with
  Thai (`th`, `Asia/Bangkok`) as the second-language example. No real recordings and no model
  weights.
- Inside `/v1` the API only grows (fields, endpoints, values); `make lint` checks it against the
  last release.
- The pull request says what changed for users and operators, new settings and their defaults,
  and any step an upgrade needs.

## Dependencies and licences

Every Python dependency must have a licence on the project's allowlist (MIT, BSD, Apache-2.0,
ISC, PSF, MPL-2.0 and a few public-domain style licences), or be named as an exception after
review. When you add or upgrade a dependency, `make licence-check` tells you whether its licence
needs recording; then run `make third-party-notices`. The rules are in
[docs/development/licences.md](docs/development/licences.md). Model weights are never added to
the repository; a new catalogue entry records the weights' licence (see [MODELS.md](MODELS.md)).
