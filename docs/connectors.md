# Providers

## What works today

| Provider | State |
| --- | --- |
| PPC Energie | Can be connected. See [what is not yet confirmed](#what-is-not-yet-confirmed). |
| Engie Romania | Can be connected. See [what is not yet confirmed](#what-is-not-yet-confirmed). |
| Simulated provider | Invented data, for trying out. Off unless you turn it on. |
| Simulated provider (SMS code) | The same, with a sign-in that asks for a code. Off unless you turn it on. |

No other provider works.

**These are unofficial connections.** Bill Collector asks PPC and Engie the way their own apps
for phones do. The providers do not offer this to other programs. Either of them may change it or
block it at any time, and then the connection stops working until the program is changed.

## Connect PPC or Engie

### What you need

The email address and password of your account in the provider's app: myPPC for PPC, MyENGIE for
Engie. Check that they work there before you type them here.

### Steps

1. Open **Accounts**. Add a household first if you have none.
2. Under **Add an account**, choose **PPC Energie** or **Engie Romania**, a household and a name.
   Choose **Add and sign in**.
3. Type the email address and the password. Choose **Sign in**.
4. The first check starts by itself. Compare what you see with the provider's app.

**Add each login only once**, also if it serves addresses in several households. After the first
check, choose the household of each address on the **Accounts** page. The limits on signing in
below are counted for each account in Bill Collector, so the same login added twice may be sent
twice as often, and its bills are counted twice.

### What Bill Collector does with your password

- After a successful sign-in it keeps the email address and password encrypted in its own
  database. The key is kept apart, see [Backup and keys](backup.md).
- It sends them only to that provider, over an encrypted connection (HTTPS): to
  `myppc.ppcenergy.ro` for PPC, to `gwss.engie.ro` for Engie.
- It only **reads**: addresses, bills and what is unpaid. It never pays anything, never sends a
  meter reading and changes nothing in your account.

### How often it signs in

- It checks each account **once a day**, in the morning (06:00 to 09:00 Romanian time, unless you
  [change it](install.md#settings)). The provider's sign-in runs out after a while, so this
  usually means sending the password once a day.
- **If the computer is off or the program is closed at that time,** the check is made as soon as
  you start the program again. One check makes up for all the days missed. Nothing is checked
  while the program is closed.
- **Check now** does the same when you ask, at most once in 15 minutes.
- **If the provider does not answer,** it tries again up to three more times within about an
  hour.
- **If the answer is not understood, or only part of it can be read,** it tries once more after
  5 minutes, and then not until the next day.
- **If the provider refuses requests,** it waits at least 6 hours.
- On such a further try it sends the password again only if it has no sign-in that still works:
  because signing in is what failed, or the sign-in ran out meanwhile. So while a provider's
  sign-in is down, the password is sent four times that morning. A refused password is never sent
  again by itself.
- It never sends the password of an account more than 3 times in 15 minutes or 8 times in 24
  hours, also across restarts. A restored backup brings back the count it holds, which then runs
  out as usual.

### If the password is refused

The account is **paused**: nothing more is sent until you sign in again, because a provider may
lock an account after several wrong passwords. The same happens if the provider answers a sign-in
in a way that leaves unclear whether it accepted the password.

1. Check the password in the provider's app or on its site. Change it there if you must.
2. In Bill Collector, choose **Sign in** next to the account and type the password.

The bills read before stay, and are still counted.

## What the pages tell you

Under the totals, the pages say in words what is wrong and with which account. **Health** shows
how the last check of each account went.

### Data incomplete

Something may be missing from the totals, or an amount is not known. So do not take a total, or
"nothing", for the whole truth. The reason under the totals says which case it is:

| Reason | What to do |
| --- | --- |
| An account was never read in full | Look at **Health**. Sign in if it asks for that; otherwise wait for the next check. |
| The last check could not read everything | It is tried once more after 5 minutes, then the next day. If it lasts, compare with the provider's app. |
| No addresses were found | If you expect bills there, look in the provider's app. See [below](#things-to-know). |
| Neither bills nor a balance for an address | Look in the provider's app. |
| Some bills have an unknown amount | For a new PPC bill, [waiting is enough](#things-to-know). Otherwise look it up in the provider's app; once it is paid, open its **Details** and choose **Mark as paid**. |
| The provider's balance is higher than the known bills | A bill or a fee may be missing. Look in the provider's app. |

### Old data

Something was last heard from more than 48 hours ago: an account, an address or an amount. It is
**still counted**, with the date it is from.

- Look at **Health**. If the account waits for you, sign in.
- If the provider is not available, wait. Bill Collector tries again every day.
- If the provider no longer reports an address that your household has left, open **Accounts** and
  choose **Stop counting** for it. This is possible only after a check that read everything and did
  not find the address. Nothing changes at the provider: the money may still be owed.

### The bills and the balance of the provider disagree

The provider gave a total for an address that does not match its bills. The totals use the bills.

- Look in the provider's app to see which is right. A payment that the provider has not yet
  registered, or a fee that is on no bill, can cause it.
- If the page shows the balance with a date ("from ..."), the provider no longer gives it for this
  address. If you are sure that nothing is owed on it, choose **Stop counting the balance** on the
  **Accounts** page.

## Things to know

- **"Paid" at PPC** means that a bill is no longer on PPC's list of unpaid documents.
- **"Paid" at Engie** means that Engie says that nothing is left to pay on the bill.
- **A new PPC bill** that is not on the list of unpaid documents shows as **Unknown** until it
  is more than three days old, and the totals say **Data incomplete** for those days. You need
  to do nothing: wait.
- **Several PPC addresses with the same payment code:** an unpaid document for which there is no
  bill yet may be shown at the wrong one of these addresses. It moves to the right one when its
  bill appears.
- **Engie, bills older than a year:** an unpaid bill from more than a year ago is still counted
  after you pay it, until you choose **Mark as paid** for it.
- **No address at all:** if a provider returns no address for an account, there is nothing on it
  that you could stop counting. The account stays **Data incomplete**. It can only be removed by
  **Delete account**, which also deletes its bills and history.
- A credit, such as an overpayment, is never taken off what you owe on other bills.

## What is not yet confirmed

The two connections were written after one read-only look at each provider, and are tested with
invented answers. **They have not yet been confirmed with the real services as part of this
program.** Compare what you see with the provider's app, above all at the start. In particular:

- **How PPC answers when nothing is unpaid** has never been seen. If it differs from what is
  expected, the check fails with "The provider's answer was different from what is expected", and
  nothing is shown as paid because of it.
- **Several addresses** under one login, at either provider.
- **Electricity at Engie**, alone or together with gas, and gas at PPC.
- Bills that are partly paid or in dispute, and credits.

## Choose which providers are offered

PPC and Engie are both offered unless you set `BILL_COLLECTOR_PROVIDERS`. See
[Settings](install.md#settings).

## Turn on the simulated provider

Set `BILL_COLLECTOR_ENABLE_SIMULATED` to `true` before you start the program.
[Install](install.md#4-turn-on-the-invented-provider-if-you-want-to-try-first) and
[Docker](docker.md#3-try-it-with-the-invented-provider-if-you-want) show how. The simulated
providers send nothing anywhere. No bill in them is real.

**Before you connect a real account, delete the simulated one:** open **Accounts** and choose
**Delete account** under it. Turning the setting off is not enough: the account stays, and its
invented bills stay in your totals.

When you sign in to it:

- **User name** and **Password**: type anything. Do not use a real password.
- **Scenario**: leave empty for normal bills. Other words act out problems, for example
  `down` or `wrong_password`.
- **Code from the text message** (SMS variant): `123456`.

## How the connections were found out

The notes are here: [how it was done](discovery/README.md), [PPC](discovery/ppc.md),
[Engie](discovery/engie.md).

## Write a connector

This part is for developers.

A connector signs in and reads. It never touches the database, the saved secrets or the clock of
the scheduler. It is one module in `src/bill_collector/connectors/` with a class that follows
`Connector` in `base.py`:

| Part | What it does |
| --- | --- |
| `manifest` | ID, name, the hosts it may reach, the fields the owner fills in |
| `login` | signs in, or returns a `Challenge` that a person has to answer |
| `answer` | continues a sign-in after a challenge |
| `refresh` | renews a session, or raises `SessionExpired` |
| `fetch` | returns a `Snapshot` of addresses, bills and balances |

Add it to `REAL` in `registry.py`, give its fields texts in `web/i18n/en.json` and `ro.json`, and
add the notice of any code you adapted to `THIRD_PARTY_NOTICES.md`.

In the manifest, every host is trusted with the credentials. Set `unique_bill_ids` only if the
provider never gives two bills of an account the same ID: a bill that is then named at another
address is taken to have moved there.

### Shared parts

- **`http.py`.** Every request goes through `send` with `ctx.http`: HTTPS only, the hosts of the
  manifest only, limits on time and size, and common errors (too many requests, bot protection,
  outage). `content` sends a body as raw bytes. `accept_status` names further statuses that the
  connector judges itself. Use `follow_redirects=False` for a request that carries the password.
  `parse_json` reads JSON without floats and refuses repeated keys.
- **`soap.py`.** `parse_soap` reads a SOAP envelope safely, `is_fault` finds a fault.
- **`common.py`.** `format_changed` and `rejected` make the two usual errors. `check_refusal`
  handles 401, 403 and redirects. `check_sign_in_error` stops a sign-in answered with 500 and
  words, which may be a refused password. `unexpired` reads a stored session. `lowest` picks an
  address when several would do.

### Rules

A wrong "paid" is worse than an error. So:

- **All or nothing.** If a request of a fetch fails, raise. The last good data stays.
- **A missing or unfamiliar field is `FORMAT_CHANGED`,** never "no bills", 0 or paid.
- **An error beside empty data is never "nothing owed".** Accept an empty list only if nothing
  unfamiliar stands beside it.
- **A refused sign-in is never retried.** `login` sends the password once; the application decides
  when to sign in again. After a sign-in that is not clearly refused and not clearly accepted,
  raise an error that pauses the account.
- **Report a balance only if it is known.** `None` means that the provider did not say. 0 means
  that it said that nothing is owed. A balance shared by several addresses goes on one only.
- **A report that is not complete says so.** If something cannot be read or placed, set
  `complete=False`.
- Never log or put in an error anything the provider or the owner sent.
- Do not retry, and save a replaced token with `ctx.save_session` before the next request.

### Tests

Tests never contact a provider, and test data is invented. Make a `Test...` class from
`ConnectorContract` in `tests/connectors/contract.py`, which checks expired sessions, failures at
every request and bot pages. Then test several days through the real database and totals, with
`tests/connectors/several_days.py`.

```sh
uv run pytest tests/connectors
```
