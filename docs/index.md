# Bill Collector

Bill Collector is a program you run yourself. It collects your household bills from Romanian
providers and shows what has to be paid. It only reads from providers. It never pays anything.

!!! warning "Early development"
    It can connect to **PPC Energie**, **Engie Romania**, **Digi** and **Vodafone** only. With
    the real services, signing in and reading the bills have been confirmed for one household;
    much else is [not yet confirmed](connectors.md#what-is-not-yet-confirmed). Check what you see
    against your provider.

## Unofficial project

Bill Collector is not made, checked or supported by any provider. It asks a provider the way the
provider's own app or website does; a provider may change or block that at any time. The terms
of a provider may restrict automated access to your account. Read them. Connect only accounts you
may use.

## Where to start

| You want to | Read |
| --- | --- |
| Run it on a Windows or Linux computer | [Install](install.md) |
| Run it in Docker | [Docker](docker.md) |
| Update to a newer version | [Without Docker](install.md#update-to-a-newer-version), [with Docker](docker.md#update-to-a-newer-version) |
| Keep your data and your key safe | [Backup and keys](backup.md) |
| Know what it protects, and what it does not | [Security](security.md) |
| Connect PPC, Engie, Digi or Vodafone, and understand the warnings | [Providers](connectors.md) |

Home Assistant: Bill Collector does not talk to Home Assistant yet. Today you can run it on any
computer beside your Home Assistant.
