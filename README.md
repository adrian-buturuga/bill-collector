# Bill Collector

A self-hosted app that collects household bills from Romanian providers and shows
what has to be paid. It only reads from providers; it never pays anything.

Early development: there is nothing to run yet.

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
