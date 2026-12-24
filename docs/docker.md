# Docker

This runs Bill Collector in Docker, reachable **from the same computer only**. You need Docker
with Compose (Docker Desktop on Windows).

Open a terminal in the folder that holds `compose.yaml`. To get the files, see
[step 1 of Install](install.md#1-get-the-files).

## 1. Build the image

```sh
docker compose build
```

This takes a few minutes the first time. The last lines say that the image was built.

## 2. Create the encryption key

The key protects the saved provider passwords. It is a file on this computer, outside the data.
Do this once. An existing key is never overwritten.

Windows (PowerShell):

```powershell
mkdir secrets
docker run --rm -v "${PWD}/secrets:/keys" bill-collector:local create-key --out /keys/bill_collector.key
icacls secrets /inheritance:r /grant:r "${env:USERNAME}:(OI)(CI)F"
```

Then copy `secrets\bill_collector.key` to a safe place, under a name that no other copy has.

Linux and macOS:

```sh
mkdir -m 700 secrets
docker run --rm --user "$(id -u):$(id -g)" -v "$PWD/secrets:/keys" bill-collector:local create-key --out /keys/bill_collector.key
cp -pn secrets/bill_collector.key ~/bill_collector.key.copy
docker run --rm --user 0 -v "$PWD/secrets:/keys" --entrypoint chown bill-collector:local 10001 /keys/bill_collector.key
```

The third line makes your copy. `-n` means an older copy is never replaced. If an older copy is
already there, move it away first, or the new key gets no copy. Move the copy to a safe place,
apart from your backups.

After the last line you cannot read the key in `secrets` any more. That is correct: it now
belongs to the application.

## 3. Try it with the invented provider, if you want

PPC and Engie are offered without any change. To try the program without a real account, open
`compose.yaml` and remove the `#` in front of this line:

```yaml
      BILL_COLLECTOR_ENABLE_SIMULATED: "true"
```

Keep the spaces in front of it.

**Before you connect a real account, delete the simulated one:** open **Accounts** and choose
**Delete account** under it. Removing the setting is not enough: the account stays, and its
invented bills stay in your totals.

To choose which real providers are offered, add `BILL_COLLECTOR_PROVIDERS` in the same place,
with the same spaces in front, for example:

```yaml
      BILL_COLLECTOR_PROVIDERS: "ppc,engie"
```

[Settings](install.md#settings) says what to write. Before you add a real account, read
[Connect PPC or Engie](connectors.md#connect-ppc-or-engie).

## 4. Start it

```sh
docker compose up -d
docker compose logs
```

The log shows `Open http://localhost:8080/setup and enter this setup token:` and the token. If
the log is still empty, wait a few seconds and run the second command again.

Then follow [step 6 of Install](install.md#6-set-it-up-in-the-browser). The computer needs
internet access for the checks.

## Everyday commands

| You want to | Command |
| --- | --- |
| Stop it (data stays) | `docker compose down` |
| Start it | `docker compose up -d` |
| See what it says | `docker compose logs` |
| Forgotten password | `docker compose down`, `docker compose run --rm bill-collector reset-admin`, `docker compose up -d`, `docker compose logs` |

!!! danger
    `docker compose down --volumes` **deletes all data**.

Backup, restore, a new key and a lost key are in [Backup and keys](backup.md).

After an update, the first start may copy the database before changing it. The copy,
`bill-collector.before-<number>.db`, lands in the data volume and holds the saved passwords
(encrypted). See [Upgrading](backup.md#upgrading).

## If it does not start

Run `docker compose logs`. The message says what to do.

**"There is a folder where the key file should be"**: you started before step 2, and Docker
made a folder. Run `docker compose down`, remove the empty folder `secrets/bill_collector.key`,
and do step 2.

Do not remove `127.0.0.1:` from the port line in `compose.yaml`. Without it, every device in
your network could reach the page, without encryption. See [Security](security.md#other-devices).
