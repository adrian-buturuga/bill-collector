# Bill Collector

A self-hosted app that collects household bills from Romanian providers and shows what has to be
paid. It only reads from providers; it never pays anything.

**Early development.** This version (milestone M1) knows only an invented provider, for trying
the app out. It cannot read real bills yet. PPC and Engie come next.

## Unofficial project

This project is not made, checked or supported by any provider. The terms of a provider may
restrict automated access to your account. Connect only accounts you are authorised to use.

## Use it

- [Install on Windows or Linux](docs/install.md)
- [Run it in Docker](docs/docker.md)
- [Backup and keys](docs/backup.md)
- [Security and its limits](docs/security.md)

To try it, turn on the invented provider with `BILL_COLLECTOR_ENABLE_SIMULATED=true`; both
install pages show how.

## Development

Needs Python 3.13 or newer and [uv](https://docs.astral.sh/uv/). See
[CONTRIBUTING.md](CONTRIBUTING.md).

```sh
python -m uv sync
python -m uv run nox
```

## Licence

MIT. See [LICENSE](LICENSE). Code of others and its licences:
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). Security problems: [SECURITY.md](SECURITY.md).
