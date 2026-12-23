# Providers

## What works today

| Provider | State |
| --- | --- |
| Simulated provider | Invented data, for trying out. Off unless you turn it on. |
| Simulated provider (SMS code) | The same, with a sign-in that asks for a code. Off unless you turn it on. |
| PPC | Comes next. Not usable yet. |
| Engie | Comes next. Not usable yet. |

The simulated providers send nothing anywhere. No bill in them is real.

## Turn on the simulated provider

Set `BILL_COLLECTOR_ENABLE_SIMULATED` to `true` before you start the program.
[Install](install.md#4-turn-on-the-invented-provider) and
[Docker](docker.md#3-try-it-with-the-invented-provider) show how.

When you sign in to it:

- **User name** and **Password**: type anything. Do not use a real password.
- **Scenario**: leave empty for normal bills. Other words act out problems, for example
  `down` or `wrong_password`.
- **Code from the text message** (SMS variant): `123456`.

## Before real providers arrive

The project had to find out how PPC and Engie describe their bills. The notes are here:
[how it was done](discovery/README.md), [PPC](discovery/ppc.md), [Engie](discovery/engie.md).
