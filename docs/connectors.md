# Providers

## What works today

| Provider | State |
| --- | --- |
| PPC Energie | Can be connected. See [what is not yet confirmed](#what-is-not-yet-confirmed). |
| Engie Romania | Can be connected. See [what is not yet confirmed](#what-is-not-yet-confirmed). |
| Digi Romania | Can be connected. See [what is not yet confirmed](#what-is-not-yet-confirmed). |
| Vodafone Romania | Can be connected. See [what is not yet confirmed](#what-is-not-yet-confirmed). |
| Simulated provider | Invented data, for trying out. Off unless you turn it on. |
| Simulated provider (SMS code) | The same, with a sign-in that asks for a code. Off unless you turn it on. |

No other provider works.

**These are unofficial connections.** Bill Collector asks PPC and Engie the way their own apps
for phones do, and Digi and Vodafone the way their own websites do. The providers do not offer
this to other programs. Any of them may change it or block it at any time, and then the
connection stops working until the program is changed.

You connect each one differently: [PPC or Engie](#connect-ppc-or-engie),
[Digi](#connect-digi), [Vodafone](#connect-vodafone).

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

## Connect Digi

### What you need

The email address and password of your Digi account on `digi.ro`, and the phone or mailbox where
Digi sends its codes.

### Steps

1. Open **Accounts**. Add a household first if you have none.
2. Under **Add an account**, choose **Digi**, a household and a name. Choose
   **Add and sign in**.
3. Type the email address and the password. Choose **Sign in**.
4. Choose where Digi should send the code, to a phone or by email, if it asks.
5. Type the code. If Digi then asks which address, choose one.
6. The first check starts by itself. Compare what you see with what Digi shows.

Each question waits 10 minutes for your answer. **Send me another code** works at most once a
minute, and each further code counts towards the limit on signing in: 3 in 15 minutes and 8 in 24
hours for an account. Add each Digi login only once, also if it serves several addresses: choose
the household of each address on the **Accounts** page.

### What is kept

- **The password is used for this one sign-in and is not saved.** After a successful sign-in,
  Bill Collector keeps the email address and the cookies that Digi gives, both encrypted.
- They go only to `www.digi.ro`, over HTTPS. It reads the list of bills and their details and
  pays nothing.
- It checks once a day, at the same hours as the [others](#how-often-it-signs-in), with the saved
  cookies. **It never asks Digi for a code by itself**: a code is asked for only when you choose
  during a sign-in where it should go.

### When the sign-in ends

Digi ends the sign-in after a while, so expect to do the steps again **after about 90 days**, and
perhaps sooner. The account then shows **Waiting for you to sign in** and is not checked. The
bills read before stay and are still counted, with the date of the last complete check; after 48
hours they are called old. Choose **Sign in** next to the account.

## Connect Vodafone

### One account for each service

A Vodafone sign-in reads **one service**, such as a phone or TV, even if your login has several.
So add **one account in Bill Collector for each service**, and sign in to each separately. Give
them names that say which is which.

Bill Collector never asks for your Vodafone password. You sign in with your browser, and hand
over the text that keeps the browser signed in.

!!! danger
    **Never give the copied text to anybody else**, and do not put it in a message, a file or a
    screenshot. Whoever has it can use your whole Vodafone account.

### Steps

For each service:

1. In Bill Collector, open **Accounts**. Under **Add an account**, choose **Vodafone**, a
   household and a name such as `Vodafone phone`. Choose **Add and sign in**. Leave this page
   open.
2. In **Chrome** or **Edge**, close every private window, then open a **new private window**
   (Ctrl+Shift+N). Other browsers are not tried.
3. In it, sign in at `vodafone.ro`.
4. Select the service that this account is for, and wait for its page to load.
5. Press **F12** and open **Console**. Copy this command, paste it there and press **Enter**:

    ```js
    copy(JSON.stringify(JSON.parse(JSON.parse(localStorage['persist:root']).auth).baseSSO))
    ```

    The browser may first ask you to type `allow pasting`. The console then shows `undefined`.
    **That is normal:** the command puts the text in your clipboard and shows nothing.

6. In Bill Collector, **paste** into the field **Copied text**. Do not send it yet. Paste first,
   because closing a private window may clear the clipboard.
7. **Close the private window without signing out.** Signing out would end what you copied.
8. Back in Bill Collector, choose **Send the text** straight away.
9. **Clear the clipboard and its history.** Copy any other word. On Windows, also press
   **Windows+V** and choose **Clear all**. If another program keeps a history of what you copy,
   delete it there.

Then do the same for the next service, again from step 1 and with a new private window.

Each copy works only once. If anything goes wrong, start again from step 2. As with passwords,
an account takes at most 3 sign-ins in 15 minutes and 8 in 24 hours. A sign-in counts once,
also when Vodafone refuses the text and you send another one: one sign-in takes up to 3 texts,
so up to 9 texts can be sent in 15 minutes and 24 in 24 hours.

### Staying connected

- Bill Collector keeps what it needs encrypted: the two tokens from the copied text and the number
  of the billing account. They go only to `authprime.vodafone.ro`, over HTTPS. It reads bills, and
  it never selects a service or changes anything.
- While it runs, it **renews the tokens every 30 minutes**. After a renewal that Vodafone did not
  answer, it tries again after 5 minutes, then waits longer each time, up to 30 minutes.
- **If the computer is off or asleep, or the program is closed, for long, the connection may be
  lost.** A pause of 8 hours has been seen to work. Longer pauses are not confirmed.
- When it is lost, the account shows **Waiting for you to sign in**. The bills read before stay.
  Do the steps again for that account: choose **Sign in** next to it and go on from step 2.
- **Health** shows when each Vodafone account was last signed in or renewed.

### What is owed at Vodafone

- What is owed is the **balance** of the service's billing account, taken from the newest bill
  backwards. A bill that the balance no longer reaches shows as paid. Vodafone's own "left to
  pay" on a bill is not used.
- **For up to 3 days after a new bill, the balance might not include it yet.** So a new bill can
  show as **Unknown**, and the totals say **Data incomplete**. Sometimes the bill before it shows
  as unknown too; what was known about it is still counted. A bill that you pay in that time may
  still show as due. You need to do nothing: wait.
- **Vodafone may list a new bill for some time without an amount.** It shows as **Unknown**,
  and so may older bills. A balance that no earlier bills add up to usually includes the new bill,
  and is then counted as owed. It may not: after a part payment or a credit, or when bills were
  paid out of order, the new bill can be missing from it. So the totals say **Data incomplete**
  until Vodafone gives the amount. You need to do nothing.
- If Vodafone lists no bill at all, nothing says what is owed, and the account stays
  **Data incomplete**.

### Messages about services

The first one stands under the totals and on **Health**. **Vodafone did not accept the copied
text** shows when you send the text. The others stand on **Health** and on the account's sign-in
page. A sign-in may say that it worked, and the check right after it then finds the problem.

| Message | What it means | What to do |
| --- | --- | --- |
| A Vodafone service ending in ... is not connected, or has not been read yet, so its bills are not included. | Your login has a service whose bills no account has read. | If you have added an account for it already, do not add it again: look at **Health** and wait, or sign in if it asks for that. Otherwise add an account and select that service when you sign in. |
| This service is already connected as ..., so nothing was stored. | The service that was selected in the browser already has an account. A sign-in that the account had stays. | Copy the text again with the service selected that this account is for. |
| This service is already connected as ..., so its bills were not stored here. | Two accounts were signed in to one service, and the first check found it. | Choose **Sign in** next to this account and select the service it is for. |
| This account is for the service ending in ..., but another one was selected. | You signed in to an account with another service selected. At a sign-in nothing is then stored, and the sign-in that the account had stays. | Sign in again with the right one, or add another account for the new one. If the account had the wrong service from the start, delete it and add it again. |
| Another service was selected in this Vodafone session. | The selection in this sign-in changed, for example because a browser stayed signed in and another service was chosen there. | Sign in again for the service that the account is for. |
| Vodafone did not accept the copied text. | The text no longer works: a browser stayed signed in, or the copy was old. | Copy it again from a new private window. |
| The provider no longer accepts the saved sign-in. | A renewal was refused, for example after a long pause. | Sign in again. |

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
| Some bills have an unknown amount | For a new bill at [PPC](#things-to-know) or [Vodafone](#what-is-owed-at-vodafone), waiting is enough. Otherwise look it up at the provider; once it is paid, open its **Details** and choose **Mark as paid**. |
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
- **"Paid" at Digi** means that Digi lists the bill under the paid ones, or says that nothing is
  left to pay on it.
- **"Paid" at Vodafone** is worked out from the balance, see
  [What is owed at Vodafone](#what-is-owed-at-vodafone).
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

The four connections were written after read-only looks at each provider, and are tested with
invented answers. With the real services, signing in and reading the bills have been confirmed for
one household at PPC, Engie, Digi and a Vodafone phone service. A bill that was paid turned to
**Paid** at PPC and Engie. Still compare what you see with the provider's app or site, above all at
the start. **Not yet confirmed:**

- **Several addresses** under one login, at PPC or Engie.
- **Electricity at Engie**, alone or together with gas, and gas at PPC.
- Bills that are partly paid or in dispute, and credits.
- **An unpaid bill at Digi** has never been seen. It is read the way an open-source project reads
  it. Codes by email and several addresses at Digi have not been seen either.
- **A Vodafone account with nothing owed, with a credit or without any bill** has never been seen.
- **How long a Digi sign-in lasts**, and how long a Vodafone sign-in survives a pause of more
  than 8 hours.

## Choose which providers are offered

PPC, Engie, Digi and Vodafone are all offered unless you set `BILL_COLLECTOR_PROVIDERS`. See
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
[Engie](discovery/engie.md), [Digi](discovery/digi.md), [Vodafone](discovery/vodafone.md).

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

In the manifest, every host is trusted with the credentials. The other settings:

| Setting | When to set it |
| --- | --- |
| `interactive_login` | A sign-in needs a person. A check then never signs in by itself. |
| `keeps_credentials` | `False` if the password is only for the request that sends it. Needs `interactive_login`, and the password must stay out of `Challenge.state`. |
| `keep_alive` | How often a session has to be renewed. A renewed session that cannot be saved is held in memory, as the one before it is spent. |
| `instructions_key` | A text with one step a line, shown above the form; what stands between backticks can be copied. |
| `unique_bill_ids` | The provider never gives two bills of an account the same ID. A bill that is then named at another address has moved there. Without it, such a bill is counted twice, so set it unless IDs repeat, above all where the address has no lasting ID. |
| `unique_locations` | One sign-in reads one billing account, whose ID means the same in every Bill Collector account. Each `Snapshot` then names it in `service` and holds no other location, no two accounts get the same one, and an account keeps the one of its first stored check. |

With `unique_locations`, `Snapshot.other_accounts` names the further billing accounts of the
login, or `None` if the provider did not tell, and the connector has a `service_of(session)`
(`NamesService` in `base.py`), so that a sign-in for the wrong one stores nothing.

A `Challenge` is a `choice`, a `code` or a `paste`. Set `sends_code` on a choice whose answer makes
the provider send a code: it is what counts as a further code. Once the provider has taken a code,
set `challenge.state["code_accepted"]`, so that the owner is not asked for it again if the next
step fails. A connector without fields returns its first question from `login` without a request.

### Shared parts

- **`http.py`.** Every request goes through `send` with `ctx.http`: HTTPS only, the hosts of the
  manifest only, limits on time and size, and common errors (too many requests, bot protection,
  outage). `content` sends a body as raw bytes. `accept_status` names further statuses that the
  connector judges itself. Use `follow_redirects=False` for a request that carries the password.
  `parse_json` reads JSON without floats and refuses repeated keys.
  A page with a captcha or a mark of bot protection counts as `BLOCKED`, unless `own_page` says
  that it is the page this step expects. It judges by the parsed structure, never by words, runs
  in another thread and must change nothing.
- **`pages.py`**, for web pages. `parse` reads a page into a tree with limits on its size.
  `cookies` and `restore` save and give back the cookies of a session, for the hosts of the
  connector only; `held_cookies` and `tidy_cookies`, around each request, drop cookies that
  cannot be sent back and limit how many are kept. A large page takes seconds, so parse and read
  it with `asyncio.to_thread`, and match no pattern whose time grows faster than the text.
- **`soap.py`.** `parse_soap` reads a SOAP envelope safely, `is_fault` finds a fault.
- **`common.py`.** `format_changed` and `rejected` make the two usual errors. `check_refusal`
  handles 401, 403 and redirects. `check_sign_in_error` stops a sign-in answered with 500 and
  words, which may be a refused password. `unexpired` reads a stored session. `lowest` picks an
  address when several would do. `bani` turns a decimal amount into money and refuses fractions of
  a ban; `believable` refuses amounts that no bill has.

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
