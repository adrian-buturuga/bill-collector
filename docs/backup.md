# Backup and keys

There are two things to keep safe, **apart from each other**:

| What | Holds | If lost |
| --- | --- | --- |
| The database | bills, addresses, saved passwords and sign-in sessions (encrypted) | your history is gone |
| The key | opens the saved passwords and sessions | you sign in to the providers again; bills stay |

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

One command puts a backup in the place of the database, on an existing installation and on an
empty one. For a new computer, first read [On a new computer](#on-a-new-computer).

Without Docker, on Windows and Linux: stop the program (**Ctrl+C**). Put the file name or path of
your backup in place of `backup-2026-01-31.db`, inside the quotation marks.

```sh
uv run --locked --no-dev bill-collector restore "backup-2026-01-31.db"
```

It says which file replaces which data, with the dates of both, and asks. Type `yes`. After
`Restored.`, start the program.

Docker (Windows and Linux), in the folder that holds `compose.yaml` and your backup. First stop
the application and put a copy of the backup into the data volume, where the application may
read it:

```sh
docker compose down
docker compose create
docker run --rm --user 0 -v bill-collector_data:/data -v "${PWD}:/restore:ro" --entrypoint install bill-collector:local -p -o 10001 -g 10001 -m 600 "/restore/backup-2026-01-31.db" /data/restore-from.db
```

Then restore it, and type `yes`:

```sh
docker compose run --rm bill-collector restore /data/restore-from.db
```

After `Restored.`, remove that copy and start the application. Do the same if you give up after a
refusal; your data is then as before.

```sh
docker compose run --rm --entrypoint rm bill-collector /data/restore-from.db
docker compose up -d
```

### What the command does

- It refuses, and changes nothing, while the program runs or another program has the database
  open, if there is not enough free space, and if the file is damaged, is not a database of Bill
  Collector or holds something that Bill Collector does not create, such as a trigger or another
  table, is from a newer version, or holds saved passwords that the key in use does not
  open. The message says which.
- If it fails later, for example because the disk fills up, it says what it left in the data
  folder. Then free some space and run it again.
- A backup of an older version is fine: the next start updates it, see [Upgrading](#upgrading).
- The database that it replaces stays in the data folder under a new name, such as
  `bill-collector.before-restore-20260131T120000Z.db`. Delete it when you no longer need it; it
  holds your bills and addresses like a backup. If that database was damaged, its files are
  kept in a folder whose name ends in `-files` instead.
- The key stays as it is.
- It never writes to your backup.

**Interrupted** (power cut, closed window)? The data folder holds either the database from before
or the restored one, never neither. Run the same command again.

### After a restore

**The password for the page is the one from the backup.** A newer one no longer works. Every
browser is signed out, also the ones that were signed in when the backup was made. Sign in with
the password from the backup. If somebody else may know that one, change it under **Settings**.

**An older backup also brings back the older password of a provider**, if you changed it since.
The next check sends it once. If the provider refuses it, the account pauses until you sign in
with the current one. Sign in to it right after the restore if you know that the password
changed.

**Vodafone will probably need a new sign-in** after an older backup, because each renewal
replaces the tokens. Choose **Sign in** next to the account if it waits for you.

Do you not know the old password? Use `reset-admin`, see
[Sign-in is locked](security.md#sign-in-is-locked).

### Back to the data from before the restore

**Key in the system keychain, and the program told you that the restored database uses an older
key?** Then starting the newer database deletes that older key, and the passwords saved in the
restored one are lost. The same happens if a rotation was cut short: the next start of the newer
database finishes it and deletes the old key. To keep them, first run
`rotate-key --new-key-file` while the restored database is in place.

**Keep the key of the kept database.** Its saved passwords need the key that it used while it
was the current database. With a key file: if you set `BILL_COLLECTOR_KEY_FILE` to another file
for the restore, set it back first (with Docker, name that file at the end of `compose.yaml`).

It is a restore like any other, of the file that the command named. Without Docker, with the
program stopped:

```sh
uv run --locked --no-dev bill-collector restore "PATH-OF-THE-KEPT-DATABASE"
```

Docker (Windows and Linux). Find the name of the file:

```sh
docker compose down
docker compose run --rm --entrypoint ls bill-collector /data
```

Put that name in place of `bill-collector.before-restore-20260131T120000Z.db`, and type `yes`:

```sh
docker compose run --rm bill-collector restore /data/bill-collector.before-restore-20260131T120000Z.db
```

After `Restored.`, run `docker compose up -d`.

### The key of a restored database

The restored database needs the key that its data used: for a backup, the one in use when it was
made; for a database kept by a restore, the one it used before that restore. If another key is
set now, the restore refuses:

- Key file: set `BILL_COLLECTOR_KEY_FILE` to that key file (with Docker, name it at
  the end of `compose.yaml`) and run the restore again.
- System keychain: the old key was deleted. Look for a newer backup, or see
  [A backup whose key is gone](#a-backup-whose-key-is-gone). If Windows still had a copy of the
  old key, the restore goes ahead, and the start tells you to move this database to a key file
  with `rotate-key --new-key-file`. Do that: starting the newer database again deletes that
  copy, and with it the passwords saved in this one.

### A backup whose key is gone

**First look for the right key.** With it, nothing is lost. If it is gone for good, add
`--without-passwords`: your bills come back, and you enter the passwords of the providers again.
The saved passwords and sessions of the providers are left out of the restored database. No key
is changed, and your backup and the database that is replaced keep theirs. With the system
keychain, the restored database gets an entry of its own at its first start. The command refuses
this option if the key in use opens the backup.

Without Docker, on Windows and Linux, with the program stopped. Type `yes` when asked:

```sh
uv run --locked --no-dev bill-collector restore "backup-2026-01-31.db" --without-passwords
```

After `Restored.`, start the program and sign in to each provider account. With a key file, the
start needs one: if yours is gone, make a new one with `create-key` first and set
`BILL_COLLECTOR_KEY_FILE` to it.

Docker (Windows and Linux), with a key file in `secrets` (a new one as in
[step 2 of Docker](docker.md#2-create-the-encryption-key) if you have none):

```sh
docker compose down
docker compose create
docker run --rm --user 0 -v bill-collector_data:/data -v "${PWD}:/restore:ro" --entrypoint install bill-collector:local -p -o 10001 -g 10001 -m 600 "/restore/backup-2026-01-31.db" /data/restore-from.db
```

Then restore it, and type `yes`:

```sh
docker compose run --rm bill-collector restore /data/restore-from.db --without-passwords
```

After `Restored.`, remove that copy and start the application:

```sh
docker compose run --rm --entrypoint rm bill-collector /data/restore-from.db
docker compose up -d
```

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

3. Restore as above. If the key was in a system keychain, or your copy of the key file is gone,
   follow [A backup whose key is gone](#a-backup-whose-key-is-gone) instead.
4. Start the program. Your password for the page is the one from the backup.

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

2. Restore as above. Without a copy of the key: build the image as in step 1, but instead of
   putting a copy in place, make a new key as in
   [step 2 of Docker](docker.md#2-create-the-encryption-key). Then follow
   [A backup whose key is gone](#a-backup-whose-key-is-gone).

## Upgrading

How to install a new version: [without Docker](install.md#update-to-a-newer-version) or
[with Docker](docker.md#update-to-a-newer-version). This section is about what happens to the
database.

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

Restore the copy **before** you install the older version: the restore is part of this version,
and it leaves the copy in its old layout. The copies are in the
[data folder](install.md#where-your-data-is).

**Did you install the older version already?** It cannot restore. Install the newer version
again, then follow these steps.

Without Docker:

1. Stop the program (**Ctrl+C**).
2. [Restore](#restore) the copy: put its whole path in place of `backup-2026-01-31.db`. The path
   is in the message of the start.
3. Install the older version again, and only then start it.

Docker, in the folder that holds `compose.yaml`:

1. Stop the application and see which copies there are:

    ```sh
    docker compose down
    docker compose run --rm --entrypoint ls bill-collector /data
    ```

2. Restore the one you need; put its name in place of `bill-collector.before-0003.db`, and type
   `yes`:

    ```sh
    docker compose run --rm bill-collector restore /data/bill-collector.before-0003.db
    ```

3. Get the files of the older version, build its image with `docker compose build`, and only
   then run `docker compose up -d`.

### When to delete it

Delete it when the new version has worked for a while, your bills look right and you have a
backup of your own. Delete all copies if your key leaked.

## Make a new key (rotation)

Do this if you want to replace the key. The program must be stopped.

**After a key leak this is not enough.** Somebody who saw the key and a copy of the database has
your provider passwords. Rotate the key **and change your passwords at the providers**.

For **Digi and Vodafone** that person has the signed-in session itself. Where the provider offers
it, end the open sessions there. Change the password, and sign in again in Bill Collector. It is
not confirmed whether a password change ends a session.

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

**Copied databases share one identity.** If you copied the data folder, or restored a backup (the
replaced database is kept), and both use the same system keychain, rotating one locks out the
other. A restore with `--without-passwords` is different: it gets an identity of its own.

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

A restore that fails removes what it made, or names it. A killed restore can leave a hidden file or folder whose name starts with
`.bill-collector.restore-` in the data folder. It holds bill data. The next restore removes it;
you can also delete it. It can also leave a folder `bill-collector.before-restore-...-files`, a copy
of the database from before; treat it like the kept database.

A killed backup can leave a hidden, partial copy beside the target, such as
`.backup.db.xxxx.tmp`. It holds bill data. Delete it.

Find them: Windows `Get-ChildItem -Force -Filter ".*.tmp"`, Linux `ls -a`, in the folder of the
key or of the backup. In Docker, a killed backup leaves it in the data volume:
`docker compose exec bill-collector ls -a /data`.
