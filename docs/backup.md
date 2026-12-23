# Backup and keys

There are two things to keep safe, **apart from each other**:

| What | Holds | If lost |
| --- | --- | --- |
| The database | bills, addresses, saved passwords (encrypted) | your history is gone |
| The key | opens the saved passwords | you sign in to the providers again; bills stay |

A backup holds your bills and addresses **not encrypted**. Keep it private.

**The saved passwords in a backup open only with the key that was in use when it was made.** After
a new key file, keep the old one for as long as you keep older backups. A key in the system
keychain is deleted when you replace it.

In the commands below, use a new file name each time. Put the date in it.

## Back up

Installed without Docker (the program may keep running). Windows and Linux:

```sh
uv run --locked --no-dev bill-collector backup --out backup-2026-01-31.db
```

You see `The backup is in ...`.

Docker (Windows and Linux):

```sh
docker compose exec bill-collector bill-collector backup --out /data/backup.db
docker compose cp bill-collector:/data/backup.db ./backup-2026-01-31.db
docker compose exec bill-collector python -c "import os; os.remove('/data/backup.db')"
```

`docker compose cp` replaces a file of the same name without asking. Use a new name.

A key in the system keychain is not in the backup and stays on that computer. So a backup of
such an installation is useful on the same computer and user only. On another computer the bills
open, but you sign in to the providers again with `reset-credentials`.

## Restore

The old database is moved aside, not deleted. Put the file name of your backup in place of
`backup-2026-01-31.db`.

Stop the program first (**Ctrl+C**).

Windows (PowerShell):

```powershell
$data = "$env:LOCALAPPDATA\bill-collector"
$old = "$data\before-restore-$(Get-Date -Format yyyyMMdd-HHmmss)"
Test-Path backup-2026-01-31.db
```

Go on only if this shows `True`.

```powershell
mkdir $old
Move-Item "$data\bill-collector.db*" $old
Copy-Item backup-2026-01-31.db "$data\bill-collector.db"
```

Linux:

```sh
data=~/.local/share/bill-collector
old="$data/before-restore-$(date +%Y%m%d-%H%M%S)"
test -s backup-2026-01-31.db && mkdir "$old" && mv "$data"/bill-collector.db* "$old"/ && install -m 600 backup-2026-01-31.db "$data/bill-collector.db"
```

Then start the program. Do not leave the old `bill-collector.db-wal` or `-shm` files beside the
restored database: they belong to the old one. The commands above move them away.

Docker (Windows PowerShell and Linux), in the folder that holds `compose.yaml` and your backup:

```sh
docker compose down
docker run --rm --user 0 -v bill-collector_data:/data -v "${PWD}:/restore:ro" --entrypoint sh bill-collector:local -c 'set -e; test -s /restore/backup-2026-01-31.db; old=/data/before-restore-$(date +%Y%m%d-%H%M%S); mkdir $old; mv /data/bill-collector.db* $old/; install -o 10001 -g 10001 -m 600 /restore/backup-2026-01-31.db /data/bill-collector.db'
docker compose up -d
```

## Make a new key (rotation)

Do this if you want to replace the key. The program must be stopped.

**After a key leak this is not enough.** Somebody who saw the key and a copy of the database has
your provider passwords. Rotate the key **and change your passwords at the providers**.

Key in the system keychain:

```sh
uv run --locked --no-dev bill-collector rotate-key
```

Key in a file (write the new key to a new file):

```sh
uv run --locked --no-dev bill-collector rotate-key --new-key-file /path/to/new.key
```

Answer `yes`. With the system keychain, the old key is deleted, so older backups no longer give
you their saved passwords (their bills still open). If the old key could not be deleted, the
command says so and names the entry; the next start tries again.

With a key file, the old file stays. Set `BILL_COLLECTOR_KEY_FILE` to the new file. Copy the new file to a safe
place.

Docker: make the new key as in [step 2 of Docker](docker.md#2-create-the-encryption-key), except
`mkdir` and `icacls`, with `bill_collector_new.key` in place of `bill_collector.key` everywhere,
also in the name of your copy. Windows users again skip the `chown` line. Then:

```sh
docker compose down
docker compose run --rm -v ./secrets/bill_collector_new.key:/run/secrets/new_key:ro bill-collector rotate-key --new-key-file /run/secrets/new_key --use-existing
```

Answer `yes`. In `compose.yaml`, change the file name at the very end to
`bill_collector_new.key`. Then `docker compose up -d`.

**Copied databases share one identity.** If you copied the data folder and both use the same
system keychain, rotating one locks out the other.

## Lost key

**First look for your copy.** With it nothing is lost. Look for `bill_collector.key.copy`,
`bill_collector_new.key.copy`, and wherever you put it. Never delete a damaged key file before
you have a working one: rename it.

- Without Docker: point `BILL_COLLECTOR_KEY_FILE` at the copy.
- Docker, Linux:

```sh
docker compose down
cp -pn ~/bill_collector.key.copy secrets/bill_collector.key
docker run --rm --user 0 -v "$PWD/secrets:/keys" --entrypoint chown bill-collector:local 10001 /keys/bill_collector.key
docker compose up -d
```

- Docker, Windows: copy the file back into `secrets` under the name at the end of
  `compose.yaml`, then `docker compose up -d`.

`cp -pn` does not replace a file that is there. Rename a wrong file first.

**Only if no copy exists:** your bills stay, but every saved provider password is deleted and you
sign in again.

Without Docker: if you use a key file, first make a new one with `create-key` and set
`BILL_COLLECTOR_KEY_FILE` to it. Then:

```sh
uv run --locked --no-dev bill-collector reset-credentials
```

Type `reset credentials` when asked.

Docker: make a new key as in step 2, then:

```sh
docker compose down
docker compose run --rm bill-collector reset-credentials
docker compose up -d
```

## Move from a key file to the system keychain

This cannot be done while keeping the saved passwords. Remove `BILL_COLLECTOR_KEY_FILE` from
your settings, run `reset-credentials` as above, and sign in to each provider again.

## Remove old keychain entries

`reset-credentials` and deleting the data leave entries in the system keychain. Their names
start with `bill-collector:` and `bill-collector-pending:`; on Windows there can also be copies
with `master-key@` in front. An entry that your current database
uses must stay: deleting it locks you out. Delete entries only if you no longer need that
database, or the key has leaked and you have already made a new one.

Windows: open **Credential Manager**, **Windows Credentials**. Or in a terminal:

```powershell
cmdkey /list | Select-String bill-collector
cmdkey /delete:bill-collector:THE-LONG-CODE
```

You do not have to do this after `rotate-key`: it deletes the old key itself, also the copy that
Windows makes, and one that an earlier version left there goes at the next start.

Linux (GNOME keyring), not tested:

```sh
secret-tool clear service bill-collector:THE-LONG-CODE
```

macOS, not tested: use **Keychain Access** and search for `bill-collector`.

## Files left behind by an interrupted command

If a command that writes a key is killed (power cut, closed window), a hidden file named like
`.NAME.a1b2c3d4.tmp` can stay beside the key. **It can hold the key.**

- It is always safe to delete it.
- When you destroy a leaked or retired key, you **must** delete these files too.

A killed backup can leave a hidden, partial copy beside the target, such as
`.backup.db.xxxx.tmp`. It holds bill data. Delete it.

Find them: Windows `Get-ChildItem -Force -Filter ".*.tmp"`, Linux `ls -a`, in the folder of the
key or of the backup. In Docker, a killed backup leaves it in the data volume:
`docker compose exec bill-collector ls -a /data`.
