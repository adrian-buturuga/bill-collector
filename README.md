# Bill Collector

A self-hosted app that collects household bills from Romanian providers and shows what has to be
paid. It only reads from providers; it never pays anything.

**Early development.** Expect faults, and check what it shows against your provider.

## What works today

- Connecting **PPC Energie**, **Engie Romania**, **Digi** and **Vodafone** accounts, which are
  checked once a day. These connections are tested with invented answers. With the real
  services, signing in and reading the bills have been confirmed for one household; much else is
  [not yet confirmed](docs/connectors.md#what-is-not-yet-confirmed).
- Digi asks for a code from time to time. For Vodafone you copy a text from your browser, once
  for each service, and the computer has to stay on.
- Totals per household and overall, in English and Romanian.
- Running on Windows, Linux or Docker, with encrypted passwords and sign-ins, backup and restore.

## What does not

- No other provider.
- No payments: it only reads.
- No notifications, no connection to Home Assistant, no interface for other programs.
- No installer and no release: you run it from the source.

## Unofficial project

This project is not made, checked or supported by any provider. It asks a provider the way the
provider's own app or website does; a provider may change or block that at any time. The terms
of a provider may restrict automated access to your account. Connect only accounts you are
authorised to use.

## Use it

- [Connect PPC, Engie, Digi or Vodafone](docs/connectors.md)
- [Install on Windows or Linux](docs/install.md)
- [Run it in Docker](docs/docker.md)
- [Backup and keys](docs/backup.md)
- [Security and its limits](docs/security.md)

To try it without an account, turn on the invented provider with
`BILL_COLLECTOR_ENABLE_SIMULATED=true`; both install pages show how.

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
