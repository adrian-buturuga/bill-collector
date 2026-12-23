# Contributing

## Set up

You need Python 3.13 or newer and [uv](https://docs.astral.sh/uv/). Write `python -m uv` if `uv`
is not on your PATH.

```sh
uv sync --locked
uv run nox
```

`nox` is the gate that must pass before every commit. CI runs the same sessions.

| Session | Checks | Needs |
| --- | --- | --- |
| `lint` | Ruff rules, complexity of at most 10, formatting | |
| `types` | mypy, strict | |
| `tests` | pytest; coverage 85%, and 95% for `vault.py` and `domain/` | |
| `security` | Bandit, pip-audit, the written exceptions | network |
| `docs` | MkDocs, strict: broken links and headings fail | |
| `wheel` | build the wheel, install it, start it | network |
| `secrets` | Gitleaks over the whole history of all branches | Docker |
| `semgrep` | Semgrep; high severity fails, the rest is listed | Docker, network |
| `hadolint`, `actionlint` | the Dockerfile and the workflows | Docker |
| `scan` | image: package list (SBOM), Grype, start test | Docker, network |
| `dast` | attacks on a running throwaway instance, signed in: OWASP ZAP and Schemathesis | Docker, minutes |
| `image` | the image and `compose.yaml` in containers | Docker |

The first five run with `uv run nox`. Run the others by name, for example
`uv run nox -s secrets`, or `uv run nox -s scan -- --platform linux/arm64`.

The images of the scanners are pinned in `tools/scanners/Dockerfile`.

## Known vulnerabilities

A dependency or image finding that cannot be fixed gets an entry in
`security-exceptions.yml`, with a reason, an owner and an expiry date at most 180 days ahead.
Never add one only to make a check green. pip-audit fails on every known vulnerability, and on a
package it could not look up. Give the GHSA number for a Python package.

Grype fails on high and critical findings that have a fix. Each of those without a fix **needs such
an exception too**. Without one, the check of a pull request lists it and passes, so that nobody's
work waits for a finding that is not theirs. The nightly scan and that of a release fail. To run those:
`uv run nox -s scan -- --needs-exceptions`. CI keeps the full result as the artifact `grype-amd64`
or `grype-arm64`.

The `dast` session fails on findings of high risk, and on those of medium risk without an exception
for the scanner `zap`.

An exception for Grype ends by itself when a fix appears. All others count until they expire: delete
them when they are no longer needed.

## Fixtures and redaction

Never commit real data. Before a recorded provider response becomes a test fixture:

- remove or replace names, addresses, emails, phone numbers, customer, contract, meter and bill
  numbers, tokens, cookies and passwords;
- keep only the fields a test needs (allow what you keep, instead of removing what you fear);
- use invented values such as `1 Example Street`;
- read the whole file yourself before you commit it.

Do not commit anything from `discovery-output/`.

## CI never contacts providers

Tests and workflows use the invented provider only. Live checks are manual, by the owner of the
account, on their own machine.

## Pull requests

Add a test for every change of behaviour. Update the documentation. If the change touches what
could be attacked or leaked, say how in the pull request.

## Code from others

Code adapted from another project keeps its copyright notice in `THIRD_PARTY_NOTICES.md`. Do not
copy from proprietary or GPL projects.

## Releases

Pushing a tag such as `v0.1.0` starts `release.yml`. It refuses unless the repository is public,
the tag matches the version in `pyproject.toml`, the commit is on `main`, and no issue labelled
`release-blocker` is open. The label must exist. Open blockers are looked for again right before
publishing. No release has been made yet.

In the repository settings, require the check **CI passed** for `main`, and add required
reviewers to the environment `release`.
