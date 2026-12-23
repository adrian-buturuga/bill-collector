# Provider discovery

Before writing a connector, we need to know how a provider describes its bills: which field
holds the amount left to pay, what the status words are, and so on. These two throwaway
scripts find that out with your own account, without writing down any of your data.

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

- It signs in once and never repeats a failed request.
- It only reads: locations, contracts, balances, bills and payments. It never pays anything or
  submits a meter reading.
- It looks at no more than 5 locations and makes no more than 40 requests, one per second.
- It talks only to the provider, over an encrypted connection, using the request format of the
  provider's mobile app.
- If a web page or bot protection answers instead of the service, it stops. It does not try to
  get around it.

## What is stored

One new file, `discovery-output/<provider>-<date>.json`. Git ignores that folder. The file has:

- `requests`: which questions were asked and whether each one worked;
- `facts`: counts and yes/no answers, such as how many bills there are or whether the balance
  equals the unpaid bills. `null` means the script could not tell;
- `shapes`: the field names of each answer, with a type in place of every value. For example,
  `"str:date(dd.mm.yyyy)"` stands for a date and `"str:decimal(,)"` for an amount. `<list>` is
  the number of items, and `<missing>` means that not every item has the field.

The only values kept as they are come from a fixed list of status fields, and only if they are
short plain words, such as "neachitata".

Your email, password, session, names, addresses, amounts, dates and account numbers are not
stored. Before writing, the script checks the finished text again: every word in it must be one
of the script's own, a field name or an accepted status, and your email, password and session
may not appear anywhere. If the check fails, it writes nothing and tells you so.

## Before you share the file

Open it in a text editor and read it through. It is short. Check that:

- the words under `status_texts` and `status_values`, and next to fields named like `status`
  or `paid`, are only statuses;
- no field name is a person, a street or a town. Field names are kept, so a provider that uses
  a one-word name as a label would show here;
- there are no amounts, dates, email addresses or long numbers. Small numbers are counts.

If anything looks personal, do not share the file. Say which provider it was and what kind of
data you saw, without copying it.

The file does show how many locations and bills the account has. If you would rather not share
that, change those numbers first.
