# Install on Windows or Linux

This page runs Bill Collector directly on a computer. For Docker, see [Docker](docker.md).

There is no installer and no release yet. You run the program from its source folder. You need
an internet connection for the first steps. Python is downloaded for you if it is missing.

## 1. Get the files

On the project's page on GitHub choose **Code**, then **Download ZIP**. Unzip it. Then open a
terminal **in that folder**. It is the folder that holds `pyproject.toml`.

- Windows: open the folder in Explorer, right-click, choose **Open in Terminal**.
- Linux: `cd` into the folder.

If you have Git, you can use this instead. It makes [updating](#update-to-a-newer-version) easier:

```sh
git clone https://github.com/adrian-buturuga/bill-collector.git
cd bill-collector
```

## 2. Install uv

uv is the tool that installs the program.

Windows:

```powershell
winget install --id=astral-sh.uv -e
```

Linux:

```sh
curl -LsSf https://astral.sh/uv/install.sh | sh
```

If `curl` is not found, install it with your system's package manager first.

Close the terminal and open it again in the folder. Then check:

```sh
uv --version
```

You see `uv` and a version number. If you installed uv with `pip` and `uv` is not found, write
`python -m uv` wherever this page says `uv`.

## 3. Install Bill Collector

Windows and Linux:

```sh
uv sync --locked --no-dev
```

You see a list of installed packages. The exact versions are fixed, and each download is checked.

### The encryption key

Bill Collector encrypts your saved provider passwords and sign-ins with a key.

**Windows:** do nothing. The key is kept in the Windows Credential Manager.

**Linux without a desktop** (a server or a Raspberry Pi): keep the key in a file.

```sh
mkdir -p -m 700 ~/.config/bill-collector
uv run --locked --no-dev bill-collector create-key --out ~/.config/bill-collector/key
echo 'export BILL_COLLECTOR_KEY_FILE="$HOME/.config/bill-collector/key"' >> ~/.profile
. ~/.profile
```

You see `The new key is in ...`. **Copy that file to a safe place**, apart from your backups.
Without the key, the saved passwords cannot be read.

**Linux with a desktop:** you may use the key file as above, or skip it. Then the key goes into
the desktop's keyring. If there is none, the program says so and you use the key file.

## 4. Turn on the invented provider, if you want to try first

PPC, Engie, Digi and Vodafone are offered without any setting. To try the program without a
real account, also turn on the invented provider. Otherwise go on with step 5.

Windows:

```powershell
$env:BILL_COLLECTOR_ENABLE_SIMULATED = "true"
```

Linux:

```sh
export BILL_COLLECTOR_ENABLE_SIMULATED=true
```

This lasts until you close the terminal.

**Before you connect a real account, delete the simulated one:** open **Accounts** and choose
**Delete account** under it. Turning the setting off is not enough: the account stays, and its
invented bills stay in your totals.

## 5. Start it

Windows and Linux:

```sh
uv run --locked --no-dev bill-collector serve
```

After a few seconds you see:

```text
Bill Collector is running. Its data is in ...
Open http://localhost:8080/setup and enter this setup token:

    (32 characters: letters, digits, - and _)
```

Leave this window open. The program runs only while it is open.

## 6. Set it up in the browser

1. Open <http://localhost:8080/setup> **on the same computer**.
2. Type the setup token, then a new password of at least 12 characters, twice.
3. Choose **Create administrator**. You see the sign-in page.
4. Type your new password and choose **Sign in**. You see the overview.
5. Choose **Add a household**. Type a name, for example `Home`, and choose **Add a household**.
6. Before you add a real account, read its part of [Providers](connectors.md): what you need,
   what the program keeps, and how often it uses it. Then, under **Add an account**, choose the
   provider, your household and a name. Choose **Add and sign in**.
7. Sign in. Each provider asks for something else:

    - [PPC or Engie](connectors.md#connect-ppc-or-engie): the email address and password of your
      account there.
    - [Digi](connectors.md#connect-digi): email address and password, then a code that Digi
      sends by text message or email.
    - [Vodafone](connectors.md#connect-vodafone): a text that you copy from your browser. Each
      service, such as phone and TV, needs an account of its own.

You see that the sign-in worked and a check was started. The **Overview** then shows your bills.

To try the invented provider instead, choose **Simulated provider**, type any user name and
password, and leave **Scenario** empty. Never type a real password there. Delete that account
before you connect a real one, as said in step 4.

## 7. Stop it

Press **Ctrl+C** in the terminal. You see `Stopping.` and then `Stopped.`

Start it again with step 5. Your data is still there.

**With a Vodafone account:** it stays signed in only while the program runs. If the computer is
off or asleep, or the program is stopped, for long, you may have to sign in to Vodafone again.
See [Staying connected](connectors.md#staying-connected).

## Update to a newer version

Your accounts, bills and settings stay: they are not in the program's folder.

1. Stop the program: press **Ctrl+C** in its terminal and wait for `Stopped.`
2. In the program's folder, make a backup. Use a new file name each time, for example with the
   date in it:

    ```sh
    uv run --locked --no-dev bill-collector backup --out "$HOME/bill-collector-2026-01-31.db"
    ```

    In the Windows Command Prompt (`cmd`), which does not know `$HOME`, write `%USERPROFILE%`
    in its place. There, changing to a folder on another drive takes `cd /d`.

    You see `The backup is in ...`. The file holds your bills and addresses **not encrypted**.
    Keep it private.

3. Get the new version.

    With Git:

    ```sh
    git pull --ff-only
    ```

    You see a list of changed files, or `Already up to date.`

    If the next step says that bill-collector is already running, the old version still runs in
    another window. Stop it there first.

    Without Git: download the ZIP again as in [step 1](#1-get-the-files), unzip it to a **new**
    folder and open a terminal there.

4. Start it. Packages that changed are installed first:

    ```sh
    uv run --locked --no-dev bill-collector serve
    ```

If you set environment variables only for one terminal, set them again in a new one before you
start. If a step shows an error, stop there: nothing is lost, and the old version still starts as
long as step 3 has not changed the files.

Then open **Health** and see that your accounts are as before. To go back, see
[Back to the version before](backup.md#back-to-the-version-before).

## Where your data is

| System | Data folder |
| --- | --- |
| Windows | `%LOCALAPPDATA%\bill-collector` |
| Linux | `~/.local/share/bill-collector` |

`BILL_COLLECTOR_DATA_DIR` chooses another folder. See [Backup and keys](backup.md) before you
rely on it.

After an update, the first start may copy the database to `bill-collector.before-<number>.db` in
this folder before changing it. See [Upgrading](backup.md#upgrading).

## Settings

Set these as environment variables before you start the program.

| Name | Meaning | Default |
| --- | --- | --- |
| `BILL_COLLECTOR_PORT` | Port of the web page | `8080` |
| `BILL_COLLECTOR_HOST` | Address it listens on | `127.0.0.1` (this computer only) |
| `BILL_COLLECTOR_DATA_DIR` | Data folder | see above |
| `BILL_COLLECTOR_KEY_FILE` | Path of the key file | none: system keychain |
| `BILL_COLLECTOR_WINDOW_START`, `_END` | Time of the daily check | `06:00`, `09:00` |
| `BILL_COLLECTOR_ENABLE_SIMULATED` | Offer the invented providers | `false` |
| `BILL_COLLECTOR_PROVIDERS` | Real providers to offer: `ppc`, `engie`, `digi`, `vodafone` | all of them |

`BILL_COLLECTOR_PROVIDERS` takes names with commas between them, such as `ppc,engie`. Left
unset, it means all real providers. The word `none` means none. A name that is not known stops
the program from starting, with a message.

Windows:

```powershell
$env:BILL_COLLECTOR_PROVIDERS = "ppc"
```

Linux:

```sh
export BILL_COLLECTOR_PROVIDERS=ppc
```

An account of a provider that is not offered keeps its data and saved sign-in details. It is not
checked, the pages say that the provider is switched off, and its data becomes old after 48 hours.
When you offer the provider again, it is checked as before.

Do not change `BILL_COLLECTOR_HOST` before you have read [Security](security.md#other-devices).
