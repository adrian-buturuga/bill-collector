# Provider discovery

Before writing a connector, we need to know how a provider describes its bills: which field
holds the amount left to pay, what the status words are, and so on. These two throwaway
scripts find that out with your own account, without writing down any of your data.

Once the connectors are built, the owner of the accounts tries them for real:
[First check with real accounts](first-check.md).

## Running a script

Use a normal terminal window (PowerShell on Windows, any shell on Linux), in the project
folder:

```sh
python -m uv run python tools/discovery/ppc.py
python -m uv run python tools/discovery/engie.py
```

Each script explains what it will do, then asks for the email and password of your account.
The password is not shown while you type. Press Ctrl+C at any time to stop; nothing is
written then.

Run each script once. If the login is refused, check your password on the provider's own site
or app before trying again, because repeated wrong logins can lock an account.

## What a script does

- It signs in once and never repeats a failed request. For Engie it also renews the session
  once, at the end, to see whether that works. One Engie balance is asked for in a second format
  if the first is rejected.
- It only reads: locations, contracts, balances, bills and payments. It never pays anything or
  submits a meter reading.
- It looks at no more than 5 locations and makes no more than 40 requests, one per second.
- It talks only to the provider, over an encrypted connection, using the request format of the
  provider's mobile app.
- It stops if the provider refuses a request, says there were too many, or answers with a web page
  or bot protection. It does not try to get around that. What it learned until then is still
  written.

## What is stored

One new file, `discovery-output/<provider>-<date>.json`. Git ignores that folder. The file has:

- `requests`: which questions were asked and whether each one worked;
- `facts`: counts and yes/no answers, such as how many bills there are or whether the balance
  equals the unpaid bills. `null` means the script could not tell;
- `shapes`: the field names of each answer, with a type in place of every value. For example,
  `"str:date(dd.mm.yyyy)"` stands for a date and `"str:decimal(,)"` for an amount. `<list>` is
  the number of items, and `<missing>` means that not every item has the field.

The only values kept as they are come from a fixed list of status fields, and only if every
word is on a fixed list of status words, such as "neachitata" or "paid". Any other text there
becomes `str:unrecognised-status`. For Engie, status numbers from 0 to 99 are shown as `code:5`.

Field names are kept, because they are what we need. A field name is replaced by `<key>` or
`<id>` if it has digits (other than a version such as `V4`), or shares a word with your email or
with any value the provider sent, unless that word is a common one for fields.

Your email, password, session, names, addresses, amounts, dates and account numbers are not
stored. Before writing, the script checks the finished text again: every word in it must be one
of the script's own, a safe field name or a status text, and your email, password and session
may not appear anywhere. If the check fails, it writes nothing and tells you so.

One risk remains: if the provider uses a one-word name, such as a surname, as a field name, and
that name appears nowhere else in its answers, it would stay in the file.

## Before you share the file

Open it in a text editor and read it through. It is short. Check that:

- the words under `status_texts` and `status_values`, and next to fields named like `status`
  or `paid`, are only statuses;
- no field name is a person, a street or a town (the remaining risk described above);
- there are no amounts, dates, email addresses or long numbers. Small numbers are
  counts, and `code:` numbers are statuses.

If anything looks personal, do not share the file. Say which provider it was and what kind of
data you saw, without copying it.

The file does show how many locations and bills the account has. If you would rather not share
that, change those numbers first.
