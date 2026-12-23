# Bill Collector

A self-hosted app that collects household bills from Romanian providers and shows
what has to be paid. It only reads from providers; it never pays anything.

Early development: the application runs, but real providers are still missing.
`compose.yaml` explains how to run it with Docker, and `bill-collector --help` lists the
commands of an installed copy.

## Development

Needs Python 3.13 or newer and [uv](https://docs.astral.sh/uv/).

```sh
python -m uv sync
python -m uv run nox
```

The second command runs the quality gate: lint, types, tests, security and docs.
The security checks contact the public vulnerability service.

## Licence

MIT. See [LICENSE](LICENSE).
