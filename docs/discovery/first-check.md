# First check with real accounts

For the owner of a PPC and an Engie account, on Windows without Docker. The data goes to the
usual place, so you can keep using it afterwards.

**Report to whoever asked you for this check.** This page is public: if you write in a public
issue of the project, put no personal data in it.

## Rules

- **If a sign-in fails, do not sign in at that provider again until you have an answer** to your
  report. You may check the password in the provider's app meanwhile.
- Type a provider password **only on the sign-in page of Bill Collector**: not in the terminal,
  not in a chat, not in a file.
- **One installation only** for the same logins: no second copy, also not in Docker.
- Send nobody amounts, addresses, bill numbers or screenshots.

## Start

Open the program's folder (it holds `pyproject.toml`; a fresh copy of the project is fine) in
Explorer, right-click, choose **Open in Terminal**. Type these one at a time.

```powershell
Get-ChildItem Env:BILL_COLLECTOR_*
```

Nothing appears. If a setting is listed, remove it for this window, for example
`Remove-Item Env:BILL_COLLECTOR_ENABLE_SIMULATED`.

```powershell
Test-Path "$env:LOCALAPPDATA\bill-collector"
```

`False` appears. `True` means that the program was used here before: go on, and it opens that
data. Sign in with the password you chose then ([forgotten](../security.md#sign-in-is-locked)). Delete any simulated account (**Accounts**,
**Delete account**), and do not add a PPC or Engie login that is there already.

```powershell
python -m uv --version
```

`uv` and a number appear. If not, [install uv](../install.md#2-install-uv) and write `uv` where
this page says `python -m uv`.

```powershell
python -m uv run --locked --no-dev bill-collector serve
```

The first time in a fresh copy, packages are downloaded first, so it needs the internet and
takes longer. Then: `Bill Collector is running. Its data is in ...` and a setup token. Leave the
window open.

- `Cannot listen on ... port 8080`: run `$env:BILL_COLLECTOR_PORT = "8090"`, start again, and use
  8090 below.
- `already running`: it is open in another window. Use that one.
- Anything else: report the message, without folder names.

## Connect

1. Open <http://localhost:8080/setup>, type the token and a new password for Bill Collector. Sign
   in. (No token shown: open <http://localhost:8080> and sign in.)
2. **Add a household**. Under **Add an account**, choose **PPC Energie**, the household and a
   name such as `PPC`, then **Add and sign in**.
3. Type your myPPC email address and password and choose **Sign in**. If the browser offers to
   save this password, say no.
4. You see that the sign-in worked and a check was started.
5. The same for **Engie Romania** with your MyENGIE login.

**If you see the sign-in form again with a message**, the sign-in failed. Bill Collector sends
nothing more to that provider until you sign in again, and **Health** says **Sign in again**. Do
not do that yet: report the message and wait for an answer. You can go on with the other
provider.

A message that the sign-in worked but **no check could start yet** is not a failure. Use **Check
now** a few minutes later.

## Compare

For each provider, put the **Overview** and **Bills** pages beside the provider's app: how many
bills are unpaid, their amounts, their due dates. Look under the totals for a sentence that says
something is wrong, and at **Health**. A PPC bill of the last three days may show as Unknown.

Copy this and answer it:

```text
                                            PPC       Engie
Sign-in worked                              yes/no    yes/no
Health says "Working"                       yes/no    yes/no
Same number of unpaid bills as in the app   yes/no    yes/no
Amounts match                               yes/no    yes/no
Due dates match                             yes/no    yes/no
A sentence stands under the totals          yes/no    yes/no
Next day: it checked by itself              yes/no    yes/no
```

For a "no", say what kind of difference: a bill more, a bill less, another amount, another date.
If there is a sentence under the totals, copy it, with "address" in place of any address and no
amounts. If **Health** does not say **Working**, copy what stands there after **State** and
**Problem**; these hold no personal data.

## The next day

Leave the program running, or start it again with the last command above (no token this time).
A new window must be opened in the program's folder, as under [Start](#start). In it, first
repeat what you did for the window before: remove a listed setting again,
and set `BILL_COLLECTOR_PORT` again if you used 8090.
The check runs between 06:00 and 09:00 Romanian time, or right after the start if the program
was not running then. **Health** shows for each account a **Last check** of today. Do not press
**Check now** first, or you will not know.

If **Health** does not say **Working** then, or on a later day, copy what stands there after
**State** and **Problem**, and do not sign in again until you have an answer.

## After paying a PPC bill

Once PPC's app shows the payment, look after the next morning's check: the bill leaves the
**Overview** and shows as **Paid** under **Bills**. If PPC has nothing unpaid left and **Health**
says "The provider's answer was different from what is expected", report that. It has never been
seen how PPC answers then. Do not sign in again because of it.

## Stop, or remove everything

Stop with **Ctrl+C** in the terminal: `Stopping.`, then `Stopped.`

Your data is in `%LOCALAPPDATA%\bill-collector`, and the key that opens the saved passwords is in
the Windows Credential Manager. To remove everything, first stop the program, then:

```powershell
Remove-Item -Recurse -Force "$env:LOCALAPPDATA\bill-collector"
```

This deletes the bills and the saved passwords (encrypted) for good. Then, **only if there is no
other installation of Bill Collector on this computer**, open **Credential Manager** from the
Start menu, choose **Windows Credentials**, and remove the generic entries whose names contain
`bill-collector`. Nothing changes at PPC or Engie.
