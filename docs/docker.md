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

The key protects the saved provider passwords and sign-ins. It is a file on this computer, outside the data.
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

PPC, Engie, Digi and Vodafone are offered without any change. To try the program without a real account, open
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

[Settings](install.md#settings) says what to write. Before you add a real account, read its part
of [Providers](connectors.md): [PPC or Engie](connectors.md#connect-ppc-or-engie),
[Digi](connectors.md#connect-digi) or [Vodafone](connectors.md#connect-vodafone).

## 4. Start it

```sh
docker compose up -d
docker compose logs
```

The log shows `Open http://localhost:8080/setup and enter this setup token:` and the token. If
the log is still empty, wait a few seconds and run the second command again.

Then follow [step 6 of Install](install.md#6-set-it-up-in-the-browser). The computer needs
internet access for the checks.

**With a Vodafone account:** it stays signed in only while the container runs and the computer is
awake. If it is stopped or asleep for long, you may have to sign in to Vodafone again. See
[Staying connected](connectors.md#staying-connected).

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

## Update to a newer version

Your data is in a Docker volume, and your key is in `secrets`. Both stay.

1. [Make a backup](backup.md#back-up).
2. Get the new version, in the folder that holds `compose.yaml`.

    With Git:

    ```sh
    git pull --ff-only
    ```

    If Git refuses because you changed `compose.yaml`, note your changes, run
    `git restore compose.yaml`, pull again and put your changes back **before** step 3. After a key
    rotation, the name of the key file at the very end is one of them.

    Without Git: download the ZIP again as in [step 1 of Install](install.md#1-get-the-files) and
    unzip it to a **new** folder. Move the folder `secrets` there, make your changes to the new
    `compose.yaml`, and open a terminal there.

3. Build the new image and start it:

    ```sh
    docker compose build
    docker compose up -d
    docker compose logs
    ```

Then open **Health** and see that your accounts are as before.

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
