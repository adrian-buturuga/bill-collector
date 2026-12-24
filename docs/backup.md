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
such an installation is complete on the same computer and user only. On another computer the bills
open, but you sign in to the providers again. See [On a new computer](#on-a-new-computer).

## Restore

Use the same steps for an existing installation and for an empty one. For a new computer, first
read [On a new computer](#on-a-new-computer).

The steps move the current database to a folder named `before-restore-...`; nothing is deleted.
The backup takes its place only if every old file could be moved. At the end you see one of
these:

- `Restored.`
- `NOT restored.` If a file could not be moved, the others were put back. Follow what the
  message says and **do not start the program before that**.

Stop the program first (**Ctrl+C**). Put the file name of your backup in place of
`backup-2026-01-31.db`, inside the quotation marks, and paste the whole block at once.

Windows (PowerShell):

```powershell
& {
  $backup = "backup-2026-01-31.db"
  $data = "$env:LOCALAPPDATA\bill-collector"
  if ($env:BILL_COLLECTOR_DATA_DIR) { $data = $env:BILL_COLLECTOR_DATA_DIR }
  $ErrorActionPreference = "Stop"
  $old = $null; $new = $null; $problem = $null
  try {
    if (-not (Test-Path -LiteralPath $backup -PathType Leaf)) { throw "The backup is missing, or it is a folder." }
    if ((Get-Item -LiteralPath $backup).Length -eq 0) { throw "The backup is empty." }
    $data = (New-Item -ItemType Directory -Force $data).FullName
    $lock = "$data\bill-collector.lock"
    if (Test-Path -LiteralPath $lock) { [IO.File]::Open($lock, "Open", "ReadWrite", "None").Close() }
    $new = "$data\restore.tmp"
    Copy-Item -LiteralPath $backup $new
    $old = (New-Item -ItemType Directory "$data\before-restore-$(Get-Date -Format yyyyMMdd-HHmmss)").FullName
    Get-ChildItem -LiteralPath $data -Force -Filter "bill-collector.db*" | ForEach-Object { Move-Item -LiteralPath $_.FullName $old }
    if (Get-ChildItem -LiteralPath $data -Force -Filter "bill-collector.db*") { throw "Old files are still there." }
    Rename-Item -LiteralPath $new "bill-collector.db"
  } catch { $problem = $_.Exception.Message }
  $ErrorActionPreference = "Continue"
  if ($problem) {
    if ($new -and (Test-Path -LiteralPath $new)) { Remove-Item -LiteralPath $new }
    if ($old) { Get-ChildItem -LiteralPath $old -Force | ForEach-Object { Move-Item -LiteralPath $_.FullName $data } }
  }
  $kept = $old -and (Get-ChildItem -LiteralPath $old -Force)
  if ($old -and -not $kept) { Remove-Item -LiteralPath $old }
  if (-not $problem) {
    if ($kept) { "The previous data is in $old" }
    "Restored."
  } else {
    $problem
    if ($kept) { "NOT restored. Do not start the program. First move the files in $old back to $data" }
    else { "NOT restored. Your data is as it was. Stop the program, check the name of the backup, and try again." }
  }
}
```

Linux:

```sh
sh <<'END'
backup="backup-2026-01-31.db"
data=${BILL_COLLECTOR_DATA_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/bill-collector}
name=$data/before-restore-$(date +%Y%m%d-%H%M%S)
lock=$data/bill-collector.lock
old=
none() { ! ls -d "$data"/bill-collector.db* >/dev/null 2>&1; }
if test -f "$backup" && test -s "$backup" && mkdir -p -m 700 "$data" &&
  { test ! -e "$lock" || flock -n "$lock" true; } &&
  install -m 600 "$backup" "$data/restore.tmp" && mkdir -m 700 "$name" && old=$name &&
  { none || mv "$data"/bill-collector.db* "$old"/; } && none &&
  mv "$data/restore.tmp" "$data/bill-collector.db"
then
  rmdir "$old" 2>/dev/null || echo "The previous data is in $old"
  echo "Restored."
else
  rm -f "$data/restore.tmp"
  if test -z "$old" || { mv -n "$old"/* "$data"/ 2>/dev/null; rmdir "$old"; }
  then echo "NOT restored. Your data is as it was. Stop the program, check the name of the backup, and try again."
  else echo "NOT restored. Do not start the program. First move the files in $old back to $data"
  fi
fi
END
```

After `Restored.`, start the program.

Docker, in the folder that holds `compose.yaml` and your backup. The last line starts the
application only after `Restored.` Here the name of the backup must have **no spaces, brackets or
quotation marks**; rename the file first if it has.

Windows (PowerShell):

```powershell
docker compose down
if ($LASTEXITCODE -eq 0) { docker run --rm --user 0 -v bill-collector_data:/data -v "${PWD}:/restore:ro" --entrypoint sh bill-collector:local -c 'cd /data; f=bill-collector.db; b=/restore/backup-2026-01-31.db; name=before-restore-$(date +%Y%m%d-%H%M%S); old=; none() { ! ls -d $f* >/dev/null 2>&1; }; if test -f $b -a -s $b && install -o 10001 -g 10001 -m 600 $b restore.tmp && mkdir -m 700 $name && old=$name && { none || mv $f* $old/; } && none && mv restore.tmp $f; then rmdir $old 2>/dev/null || echo The previous data is in /data/$old; echo Restored.; else rm -f restore.tmp; if test -z $old || { mv -n $old/* . 2>/dev/null; rmdir $old; }; then echo NOT restored. Your data is as it was. Check the name of the backup and try again.; else echo NOT restored. Do not start the application. First move the files in /data/$old back to /data.; fi; exit 1; fi' }
if ($LASTEXITCODE -eq 0) { docker compose up -d }
```

Linux:

```sh
docker compose down &&
docker run --rm --user 0 -v bill-collector_data:/data -v "$PWD:/restore:ro" --entrypoint sh bill-collector:local -c 'cd /data; f=bill-collector.db; b=/restore/backup-2026-01-31.db; name=before-restore-$(date +%Y%m%d-%H%M%S); old=; none() { ! ls -d $f* >/dev/null 2>&1; }; if test -f $b -a -s $b && install -o 10001 -g 10001 -m 600 $b restore.tmp && mkdir -m 700 $name && old=$name && { none || mv $f* $old/; } && none && mv restore.tmp $f; then rmdir $old 2>/dev/null || echo The previous data is in /data/$old; echo Restored.; else rm -f restore.tmp; if test -z $old || { mv -n $old/* . 2>/dev/null; rmdir $old; }; then echo NOT restored. Your data is as it was. Check the name of the backup and try again.; else echo NOT restored. Do not start the application. First move the files in /data/$old back to /data.; fi; exit 1; fi' &&
docker compose up -d
```

**You see neither message** (power cut, closed window)? Look into the data folder. If
`bill-collector.db` is missing there, move all files from the newest `before-restore-...` folder
back. If it is there, either nothing was changed yet or the restore is complete. A file
`restore.tmp` is a copy of your backup; delete it.

### After a restore

**The password for the page is the one from the backup.** A newer one no longer works. A browser
that was signed in when the backup was made can be signed in again, even if you signed it out
later. That happens if it signed in less than 7 days ago and if, according to the backup, it was
used in the last 12 hours. So do this right after the start:

1. Sign in with the password from the backup.
2. Open **Settings** and change the password. This signs out every browser. Then sign in again.

Do you not know the old password? Use `reset-admin`, see
[Sign-in is locked](security.md#sign-in-is-locked). It also signs out every browser.

### Back to the data from before the restore

**Key in the system keychain, and the program told you that the restored database uses an older
key?** Then starting the newer database deletes that older key, and the passwords saved in the
restored one are lost. The same happens if a rotation was cut short: the next start of the newer
database finishes it and deletes the old key. To keep them, first run
`rotate-key --new-key-file` while the restored database is in place.

Without Docker: stop the program, move the files whose names start with `bill-collector.db` out
of the data folder into a new folder, and move the files from `before-restore-...` into the data
folder. Never mix files of the two: `-wal` and `-shm` belong to one database only.

Docker (Windows and Linux): stop the application and find the name of the folder.

```sh
docker compose down
docker compose run --rm --entrypoint ls bill-collector /data
```

Put that name in place of `before-restore-20260131-120000`:

```sh
docker run --rm --user 0 -v bill-collector_data:/data --entrypoint sh bill-collector:local -c 'cd /data; old=before-restore-20260131-120000; f=bill-collector.db; name=replaced-$(date +%Y%m%d-%H%M%S); if ! test -f $old/$f; then echo NOT moved. Your data is as it was. Check the name of the folder.; exit 1; fi; if test -e bill-collector.lock && ! flock -n bill-collector.lock true; then echo NOT moved. The application is still running. Run docker compose down first.; exit 1; fi; if mkdir -m 700 $name && { ! ls -d $f* >/dev/null 2>&1 || mv $f* $name/; } && mv $old/* .; then rmdir $old $name 2>/dev/null; echo Moved back.; else echo NOT moved completely. Do not start the application. The previous files belong into /data, the restored ones are in /data/$name.; exit 1; fi'
```

`NOT moved.` means that nothing was changed; follow what it says. After `Moved back.`, run
`docker compose up -d`. The restored data is now in a folder named
`replaced-...`.

### The key of a restored database

The restored database needs the key from when the backup was made. If you replaced
the key since then:

- Key file: use the old key file again.
- System keychain: the old key was deleted, so the start says that no key matches. Look for a
  newer backup, or give up the saved passwords in this one with `reset-credentials`. If Windows
  still had a copy of the old key, the program finds and uses it, and tells you to move this
  database to a key file with `rotate-key --new-key-file`. Do that: starting the newer database
  again deletes that copy, and with it the passwords saved in this one.

### On a new computer

You need the backup and your copy of the key file. A key in the system keychain cannot be moved:
then your bills come back, and you sign in to the providers again.

Without Docker:

1. Follow [Install](install.md) up to the end of step 3, but do not create a key.
2. Key file: put your copy where you want to keep it, outside the data folder, and set
   `BILL_COLLECTOR_KEY_FILE` to it. On Linux, with `my-key.copy` as the name of your copy:

    ```sh
    mkdir -p -m 700 ~/.config/bill-collector
    install -m 600 my-key.copy ~/.config/bill-collector/key
    echo 'export BILL_COLLECTOR_KEY_FILE="$HOME/.config/bill-collector/key"' >> ~/.profile
    . ~/.profile
    ```

3. Restore as above.
4. Only if the key was in a system keychain: run
   `uv run --locked --no-dev bill-collector reset-credentials`.
5. Start the program. Your password for the page is the one from the backup.

Docker:

1. Do [step 1 of Docker](docker.md#1-build-the-image), but not step 2. Put your copy of the key
   in place instead. `my-key.copy` stands for its name.

    Windows (PowerShell):

    ```powershell
    mkdir secrets
    Copy-Item my-key.copy secrets\bill_collector.key
    icacls secrets /inheritance:r /grant:r "${env:USERNAME}:(OI)(CI)F"
    ```

    Linux:

    ```sh
    mkdir -m 700 secrets
    install -m 600 my-key.copy secrets/bill_collector.key
    docker run --rm --user 0 -v "$PWD/secrets:/keys" --entrypoint chown bill-collector:local 10001 /keys/bill_collector.key
    ```

2. Run `docker compose create`. It makes the empty data volume and starts nothing.
3. Restore as above.

## Upgrading

A new version may have to change how the database is laid out. Before it does, it writes a copy
of the database as it was into the data folder:

```
bill-collector.before-0003.db
```

The number says which layout the copy has. The start names the file:
`The database is being updated. A copy of it as it was is in ...`. In Docker it is in the data
volume, and the message is in `docker compose logs`.

If a file of that name exists with other content, the new copy gets the date and time (UTC) in its
name. If an earlier copy has exactly the same content, for example when an update is tried again,
no new one is written. The program never replaces or deletes these copies.

If the copy cannot be made, the start fails with a message, and the database is not changed. Free
some disk space, check that the data folder can be written, and start again.

**Treat the copy like a backup.** It holds your bills and addresses not encrypted, and your saved
passwords (encrypted). It also keeps what you delete later, such as an account.

### Back to the version before

The older version cannot open the upgraded database. What was recorded after the upgrade is lost
by going back.

**Which copy:** the one that the start named when it upgraded. If you no longer have that message,
take the **newest** copy. Of the names, the one without a date is the **oldest**; among the others,
the later date and time is newer. The oldest copy can be months old.

Without Docker:

1. Stop the program (**Ctrl+C**).
2. Install the older version again.
3. [Restore](#restore) with the copy as the backup: in the block, put its whole path in place of
   `backup-2026-01-31.db`. The path is in the message of the start; the copies are in the
   [data folder](install.md#where-your-data-is).

Docker, in the folder that holds `compose.yaml`. The copy has to be fetched from the container, so
do **not** run `docker compose down` first: it removes the container.

1. Stop the application:

    ```sh
    docker compose stop
    ```

    If you ran `docker compose down` already, run `docker compose create` instead. It makes a new
    container and starts nothing.

2. See which copies there are:

    ```sh
    docker compose logs
    docker compose run --rm --entrypoint ls bill-collector /data
    ```

3. Fetch the one you need:

    ```sh
    docker compose cp bill-collector:/data/bill-collector.before-0003.db .
    ```

4. Get the files of the older version and build its image: `docker compose build`.
5. [Restore](#restore) with the Docker commands there. Put the file name of the copy in place of
   `backup-2026-01-31.db`. They start the application at the end.

### When to delete it

Delete it when the new version has worked for a while, your bills look right and you have a
backup of your own. Delete all copies if your key leaked.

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

With a key file, the old file stays. Set `BILL_COLLECTOR_KEY_FILE` to the new file. Copy the new
file to a safe place.

Docker: make the new key as in [step 2 of Docker](docker.md#2-create-the-encryption-key), except
`mkdir` and `icacls`, with `bill_collector_new.key` in place of `bill_collector.key` everywhere,
also in the name of your copy. Windows users again skip the `chown` line.

**Use a name that is not in `secrets` yet, every time.** After the first rotation
`bill_collector_new.key` is the key in use. The next time, take for example
`bill_collector_2027-01.key`, here and in the commands below. Never delete, rename or replace the
file that is named at the end of `compose.yaml` to make room: it is the live key.

Then:

```sh
docker compose down
docker compose run --rm -v ./secrets/bill_collector_new.key:/run/secrets/new_key:ro bill-collector rotate-key --new-key-file /run/secrets/new_key --use-existing
```

Answer `yes`. In `compose.yaml`, change the file name at the very end to
the new name. Then `docker compose up -d`.

**A rotation in the system keychain that was cut short** (power cut, closed window) is finished
by the next start, which also deletes the old key.

**Copied databases share one identity.** If you copied the data folder, or moved a database aside
to restore a backup, and both use the same system keychain, rotating one locks out the other.

## Lost key

**First look for your copy.** With it nothing is lost. Look for `bill_collector.key.copy`,
`bill_collector_new.key.copy`, and wherever you put it. Never delete a damaged key file before
you have a working one: rename it.

- Without Docker: point `BILL_COLLECTOR_KEY_FILE` at the copy.
- Docker, Linux. In the first line, put the file name at the very end of your `compose.yaml`.
  After a rotation it is another one, for example `bill_collector_new.key`:

```sh
key=bill_collector.key
docker compose down
cp -pn ~/$key.copy secrets/$key
docker run --rm --user 0 -v "$PWD/secrets:/keys" --entrypoint chown bill-collector:local 10001 /keys/$key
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

A start that is killed while it copies the database before an upgrade leaves such a file in the
data folder, named like `.bill-collector.before-0003.db.xxxx.tmp`. It holds bill data and saved
passwords (encrypted). The following starts name it; delete it.

A killed restore can leave `restore.tmp`, a copy of the backup, in the data folder. Delete it.

A killed backup can leave a hidden, partial copy beside the target, such as
`.backup.db.xxxx.tmp`. It holds bill data. Delete it.

Find them: Windows `Get-ChildItem -Force -Filter ".*.tmp"`, Linux `ls -a`, in the folder of the
key or of the backup. In Docker, a killed backup leaves it in the data volume:
`docker compose exec bill-collector ls -a /data`.
