# Bill Collector: design

Date: 2026-12-23. Status: approved by the owner on 2026-12-23.

Items marked **[call]** are proposals by the author, not owner decisions. Items marked **[unverified]** come from reading third-party code or public pages and have not been tested with a real account.

## 1. Intent

Pull household bills from Romanian providers automatically, and show in one place what has to be paid each month and what is outstanding. It should be good enough to publish on GitHub, so others can use it and add providers.

**Goals**

- Connectors for PPC, Engie, Digi, Vodafone, Telekom and BC Stars (plata-club.ro).
- A daily check per account, covering both bills and connector health.
- Several households, kept separate within one interface.
- Three outputs: web dashboard, Prometheus endpoint, Home Assistant.
- Runs as a local Python app or a Docker image, on a machine that is always on (confirmed by the owner).
- Credentials protected at rest, in transit and in logs.
- A pipeline that enforces quality and security, and a security review at every milestone.

**Non-goals**

- Making payments or submitting meter readings. The collector is read-only towards providers.
- Bypassing captchas. Where one exists, a person signs in.
- Hosting other people's credentials as a service.
- Separate logins or permissions per household in v1 **[call]**: one administrator sees all households.
- Consumption analytics, PDF storage, reading bills from email. Email stays a possible fallback.

**Anti-goals: these would make it a failure even if it runs**

- Showing a bill as paid, or a total as zero, when the truth is "we could not check".
- Locking the owner out of a provider account through repeated login attempts.
- Leaking credentials or personal data through logs, metrics, test fixtures or the public repo.

## 2. Approaches considered

| Approach | Trade-off | Outcome |
|---|---|---|
| Standalone collector | Independent of any platform and serves every output; we maintain the connectors | **Chosen by the owner** |
| Existing Home Assistant integrations | Fastest to try; tied to Home Assistant, several projects, one needs a paid licence | Rejected |
| Parsing bill emails | No logins or captchas; payment status may be missing | Possible fallback |

## 3. Core architecture

One Python process with one database. No queue, worker fleet or separate frontend.

```
 Providers                      bill-collector (one process)
+-----------+   HTTPS   +------------------------------------------------+
| PPC       |<----------| Connectors  (fetch + parse, nothing else)      |
| Engie     |           |      ^ session          | snapshot              |
| Digi      |           |      |                  v                       |
| Vodafone  |           | Runner / scheduler --> Core rules --> SQLite    |
| Telekom   |           |      ^                                  |       |
| BC Stars  |           | Credential vault                        v       |
+-----------+           |                                  Read service   |
                        |                    +-----------+------+------+ |
                        |                    v           v      v      v |
                        |                Dashboard    REST  /metrics MQTT|
                        +--------------------|-----------|------|------|-+
                                          Browser     Scripts  Prom.   HA
```

Two rules hold it together:

1. **Connectors never touch the database, vault or scheduler.** They receive a session and return a snapshot.
2. **Outputs never contact providers.** They read stored data, so a dashboard refresh or Prometheus scrape cannot trigger a login.

### 3.1 Technology **[call]**

Python 3.13, `uv`, FastAPI, httpx, Pydantic, SQLAlchemy with Alembic, SQLite in WAL mode. The dashboard is server-rendered (Jinja and a vendored copy of HTMX) with no Node build and no external assets. `selectolax` parses HTML; `defusedxml` parses SOAP.

### 3.2 Data model

```
Household 1--n Account 1--n Service location 1--n Bill
                  |
                  +--1 encrypted secret      +--n Check run
```

- **Household**: name and a stable slug, e.g. `home`, `parents`.
- **Account**: one login at one provider, with a default household. The same provider can be added several times.
- **Service location**: an address, contract or billing account found under the login. It inherits the account's household **but can be reassigned**, because one Digi or PPC login can cover several addresses.
- **Bill**: provider bill ID, number, issue date, due date, total, remaining amount (nullable), currency, provider status text, first seen, last seen. Unique on location and provider bill ID, so repeated checks update rather than duplicate.
- **Manual override**: optional on a bill, with a timestamp.
- **Outstanding balance**: optional, per location, with a timestamp. Some providers report only a balance.
- **Check run**: start, end, outcome, error category, bill count. No response bodies.

Money is stored as integer minor units plus currency, never floating point. Currencies are never added together.

### 3.3 Status rules

The core derives status; connectors only report facts. "Today" is evaluated in Europe/Bucharest.

| Status | Condition |
|---|---|
| `paid` | Remaining is 0, or the provider explicitly says paid |
| `overdue` | Remaining above 0 and the due date has passed |
| `partial` | Remaining above 0 but below the total, not past due |
| `unpaid` | Remaining above 0, not past due |
| `unknown` | The provider did not give enough information |

**Totals [call].** Every unpaid amount falls into exactly one group:

- **Outstanding**: past its due date, or a provider balance with no due date.
- **To pay this month**: due between today and the end of the calendar month.
- **Upcoming**: due in a later month. Shown separately, not part of "due now".
- **Total due now** = Outstanding + To pay this month. All outputs use this definition.

A month view also lists every bill by due month, paid or not, so past months stay comparable.

**Bills or balance.** Each location uses one source for totals, never both. If every bill's status is known, the bills count. If any is `unknown` and the provider gives a balance, the balance counts instead, as Outstanding. The balance may never replace a larger known debt: if it is lower than the known unpaid bills, the bills still count and the total is flagged as disagreeing and incomplete. If known bills and balance disagree, the bills count and a warning shows both. If the balance is the higher one, a bill may be missing, so the total is also `incomplete`; bills marked as paid by the owner explain a balance up to their amount, because the provider may not have registered the payment yet. A marked bill of unknown amount explains its total, or nothing if that is unknown too.

**Failed and stale checks.** The last good data stays visible with its age **and stays in the totals**. After 48 hours without success it is marked stale. The same limit applies to a single address or contract that the provider stops reporting while something is still owed there. A bill missing from the latest report is marked as no longer listed, but still counts. Every total carries a completeness state: `complete`, `stale` (includes old data) or `incomplete` (an account has never succeeded, a check did not read everything and none has succeeded since, an amount is unknown, a balance is higher than the bills explain, or a balance may not have caught up with a changed total). One broken account therefore flags a household total but does not blank it.

**A check that did not read everything.** A provider may name a debt that cannot be placed, or leave a part unread. From a check that ended `PARTIAL` until the next one that ends `OK`, the account is `incomplete`, its totals are never "nothing to pay", and the owner is told that something may be missing. A failed, running or interrupted check in between changes nothing. The order in which checks were started decides, not their times. The account stays so while it is paused, switched off, old, or partly dismissed; `incomplete` outranks `stale`, and the age is still told. This holds for every connector.

**Manual correction.** The owner can mark a bill as paid, for example when it disappeared from the provider's list. This is local only, shown as manual, reversible, and dropped if the provider later reports a changed remaining amount or a changed total, also when it repeats the old remaining amount. A total in another currency is a changed one. A total that is left out is not, and neither is a first total for a bill that had none; only without a remaining amount is it compared with the one last given.

**What the provider drops.** Its bills and last balance stay, so an address that was left, or whose ID the provider changed, would count for ever, possibly twice. The owner, and only the owner, can stop counting it: an address once a later check that ended `OK` did not report it (never on the word of a check dated ahead, or of one during or after which the clock was set back, or after which a check is still running or was interrupted), or a balance that the latest report of the address left out. It is asked to confirm what will no longer count, is shown the last balance kept for it with its date if that is another amount, is told that the amount may still be owed, and is asked again if any of this has changed meanwhile, also if only the same balance was given once more. A dismissed address stays visible as not counted and is in no total, count or warning. Without its balance an address counts its bills only, as if no balance had ever been given. The dismissal ends by itself when the provider reports the address again, or gives a balance again, and the owner can count it again at any time. A dropped address that has no bills and a last balance of 0 or less holds nothing to pay, so that balance does not make the account old. While only a running or interrupted check keeps an address from counting as dropped, the accounts page says so. An account for which the provider returns no address has nothing that can be dismissed: only deleting it, with its history, removes it.

**Amounts the provider leaves out.** A missing balance or remaining amount means that the provider did not say, never 0. The last one given is kept with the time it was given, shown with that time, and marked stale after the same 48 hours if a total depends on it. Only an explicit 0 or "paid" clears it. If the total of a bill changes and no remaining amount is given, the last one no longer holds, and the bill is `unknown`. A kept balance is compared with the bills by the rules above and never added to them, and it does not cover a bill of unknown amount. One of 0 or less that is lower than the known open amounts is no disagreement, and so makes nothing old, if every one of those amounts was given after it: an old 0 says nothing about a newer bill. One above 0 may hold a debt that no bill names, so being lower stays a disagreement however often the amounts are repeated. A higher one still is. A new balance above the kept amounts of bills counts instead of them. A balance may also not have caught up with a total that changed without a remaining amount. From then until a remaining amount is given, while such a bill is `unknown`, a balance that counts instead of the bills makes the total `incomplete` if it is below the known open amounts plus the totals of all `unknown` bills, in its currency. A bill that is called paid causes nothing while it is, but does again if the provider takes that back. Paid bills and bills marked as paid do not count in this, and bills whose amount was simply never given do not cause it on their own. An address for which neither a bill nor a balance was ever given makes the total `incomplete`, also after the provider stops reporting it, and so does an account for which no address was found.

**A bill that moves.** Some providers give every bill of a login an ID of its own, whatever the address (the connector says so). If such a provider reports a bill at another address of the account and no longer at the old one, the stored bill moves there, with its history and the owner's mark, and the rules above apply as if it had always been there; it is never counted twice. This also holds for a report that did not read everything, and between households. A bill moved away from an address that the owner dismissed counts again. If the report gives the old address no balance, the balance kept there is lowered by what the bill stood for in it, its open amount or what the owner's mark explained, but not below 0; its time stays. This only happens if the balance was given at the same time as that amount or later, in the same currency, and the amount is known. Otherwise it stays, because an older balance may be another debt, which can only show too much. A kept balance may therefore be lower than what the provider gave, and no text claims otherwise. A bill that the report still lists at the old address stays there too. If both addresses already hold a copy, one remains: the one that stands for the largest debt (an open amount before an unknown one, that before one the owner marked, that before a paid one), then the one with the higher total, then the one reported last.

- `unknown` bills are listed and counted next to totals, never silently treated as zero.
- A bill missing from a later response keeps its last state; absence alone does not mean paid.

### 3.4 Connector contract

```python
class Connector(Protocol):
    manifest: Manifest   # id, name, allowed hosts, credential fields, keep-alive interval

    async def login(self, ctx: Context, credentials: Credentials) -> Session | Challenge
    async def answer(self, ctx: Context, challenge: Challenge, reply: Reply) -> Session | Challenge
    async def refresh(self, ctx: Context, session: Session) -> Session
    async def fetch(self, ctx: Context, session: Session) -> Snapshot
```

- `Challenge` covers any step that needs a person: choosing an SMS target, typing a code, pasting a browser token. One whose answer makes the provider send a code says so. A connector without credential fields starts with a challenge and makes no request for it.
- The manifest also says whether the password is kept, whether bill IDs are unique across the addresses of an account, and whether an account is for one service of a login. A snapshot of such a connector names the service that was read and, if the provider tells them, the other billing accounts of the login. No two accounts may have the same service, and an account keeps the one of its first stored check.
- `Context` supplies an HTTP client restricted to the manifest's hosts, a redacting logger, a clock, and `save_session()`, which stores rotated tokens immediately.
- `Snapshot` contains locations, bills, balances and a completeness flag. A partial result is never presented as complete.
- Errors have fixed categories: `invalid_credentials`, `action_required`, `rate_limited`, `blocked`, `provider_unavailable`, `format_changed`, and `login_limit`, which only the application sets.
- One answer is stored only if it is believable, for every connector: at most 200 addresses and 2,000 bills in all, and no NUL or lone surrogate in a label, ID, number or status. A connector reads no amount above 1,000,000,000.00 in either direction. Anything else is `format_changed`, and the last good data stays.
- `format_changed` is raised when expected fields are missing. An unexpected page is an error, never "no bills".

Connectors ship inside the project and are added by pull request. Installing third-party plugins at runtime is excluded from v1 **[call]**, since a plugin would be able to read credentials.

### 3.5 Scheduler and daily job

- Each account is checked **once a day**, at a stable time spread across a configurable window (default 06:00-09:00).
- A check missed while the app was off runs shortly after startup.
- Temporary failures are retried up to three times with increasing delays. An answer that was not understood, or not in full (`format_changed`, or a check that ended `PARTIAL`), is repeated only once in its slot, after 5 minutes: it is rarely gone within the hour, and the later repeats would send the password again. In a slot with both kinds, such an answer is followed by a repeat only if it is the first of its kind there, and there are never more than three repeats in all. `rate_limited` and `blocked` wait for the next day. There are always at least 6 hours between such a refusal and the next automatic contact, including session keep-alive, unless a check the owner asked for succeeds in the meantime, and at least 15 minutes between any attempt and the daily check.
- `invalid_credentials` and `action_required` **pause the account** until the owner acts, preventing lockouts and unwanted SMS codes. The same applies when a sign-in ends in a way the connector does not recognise, or its result or its session could not be recorded: a password is never resent automatically after an unclear sign-in. A sign-in that only timed out, was cut off by a normal shutdown, or met an unavailable provider may be retried within the limits above.
- A sign-in that meets an unavailable provider is retried like any temporary failure, so during an outage of the sign-in the password is sent up to four times in one morning.
- "Check now" is available with a 15-minute cooldown per account. The check after a guided sign-in follows the same cooldown, unless the last check failed because a sign-in was needed.
- While the 6-hour pause of a refusal holds, "Check now" sends nothing and offers "Check anyway", which starts one check if the pause is still the one the page showed. The cooldown and the sign-in limit apply to it.
- Sending the password is limited to 3 times in 15 minutes and 8 times in 24 hours per account, whether a guided sign-in or a check does it. The count is kept in the database, so a restart does not forget it. The time of an attempt is never changed: while it is later than the clock, which was wrong then or before, the attempt counts from when it was first seen like that, and afterwards from its own time again. So if the clock was up to a day ahead when a password was sent, the wait can last up to 48 hours. A check that would exceed it sends nothing, fails as `login_limit` (which only the application sets), leaves the account state as it was, and starts neither the 15-minute cooldown nor the 6-hour pause. It is delayed, not dropped: it runs as soon as the limit allows, or once a session has been saved since, without using up a retry, unless a check of the same day has succeeded, and not within 15 minutes of the last attempt. While the limit holds and no session has been saved since, "Check now" and "Check anyway" do not start a check and name the time; the check after a guided sign-in always may. Runs dated ahead, left by a clock that was set back, start no checks and end no pause. A pause after a refusal, a paused account and a switched-off provider still hold it back. If the provider refuses a guided sign-in as `rate_limited` or `blocked`, the 6-hour pause applies to automatic contact, and another sign-in in that time needs an explicit confirmation.
- One operation at a time per account, one process per database, enforced by a lock.
- **Session keep-alive is a separate, lightweight job**, used only by connectors that declare it. Vodafone declares 30 minutes. A renewal that meets an outage is tried again after 5 minutes, doubling up to the interval. A refused one pauses the account, as only the owner can sign in again.
- A connector that needs the owner to sign in, such as Digi or Vodafone, is never signed in by a check, so no check can make a provider send a code.

### 3.6 Credentials and security

**Storage**

- Passwords, cookies and tokens are encrypted with AES-256-GCM before reaching the database. Each record has a unique nonce and is bound to its account, so records cannot be swapped.
- The master key is never in the database or data folder. Local installs use the operating system keychain; Docker uses a mounted secret file. The app refuses to start if encrypted data exists and the key is missing or wrong.
- A CLI command rotates the key. Losing it means re-entering credentials; bill history survives.
- A CLI command restores a backup while the application is stopped. It judges a copy of the file before changing anything, keeps the replaced database, ends every web session and never changes a key. A file that holds a trigger, a view, a virtual table, or a table or index that the application does not create at its revision is refused before any of it runs, also a kept database or a copy made before an upgrade. A backup that the key in use does not open is refused; `--without-passwords` restores one whose key is gone, leaving out the saved provider passwords and sessions; with the system keychain, that database gets an identity and a key entry of its own.
- Secrets are write-only in the UI and API: they can be replaced or deleted, never displayed.
- The Digi password is used for the sign-in and not stored; the Vodafone password is never asked for.
- The notes of which service an account reads and which others a login has hold billing account numbers and are not encrypted, like the bills.

**Limits, to be stated in the docs:** the Vodafone tokens give access to the whole Vodafone account. Someone who controls the running machine can obtain the key. Bills and addresses are not encrypted by the app, so disk encryption and protected backups are recommended.

**Application**

- One administrator, with an Argon2id password hash, secure session cookies, CSRF protection and login throttling. First-run setup needs a one-time token printed to the console. Browsers that have signed in before, or completed the setup, are throttled separately from unknown ones, so another device on the network cannot keep the owner out by failing on purpose. A correct setup token always works, even while wrong ones are throttled.
- API and metrics use separate, revocable, read-only tokens, stored hashed.
- Local installs listen on `127.0.0.1`. The sample Compose file publishes only to localhost. Remote access needs an HTTPS reverse proxy, with trusted proxies configured explicitly.
- Outgoing requests only reach each connector's allowed hosts, with TLS verification on and redirects rechecked.
- Provider text is untrusted: escaped in HTML, size-limited, with a strict content security policy.
- Logs use an allowlist of fields. Bodies, headers, addresses and bill numbers are never logged.

### 3.7 Presentation

**Dashboard**

```
Bill Collector      [ All households v ]            Last check 07:42
---------------------------------------------------------------------
 To pay in December     Outstanding         Total due now
 412.30 RON             89.00 RON           501.30 RON
                        1 overdue           1 account: old data
---------------------------------------------------------------------
 HOME
 Overdue   Digi       due 15 Dec      89.00 RON
 Unpaid    Engie      due 28 Dec     231.10 RON
 Unpaid    PPC        due 30 Dec     181.20 RON
 PARENTS
 !  Vodafone   sign-in needed, data from 3 days ago      [ Fix ]
```

(Sample data.) Pages: overview, bill history with filters, accounts and guided sign-in, connector health, settings. English and Romanian **[call]**.

**REST API**: read-only, versioned under `/api/v1`, with an OpenAPI description, filterable by household.

**Prometheus**, at `/metrics`:

```
billcollector_amount_due{household,provider,account,currency}
billcollector_amount_overdue{household,provider,account,currency}
billcollector_amount_upcoming{household,provider,account,currency}
billcollector_data_complete{household,provider,account}
billcollector_bills{household,provider,account,status}
billcollector_next_due_timestamp_seconds{household,provider,account}
billcollector_last_success_timestamp_seconds{household,provider,account}
billcollector_account_state{household,provider,account,state}
```

`account` is a random short ID. Bill numbers, names, addresses and customer codes never become labels. `amount_due` is Total due now. Stale amounts keep their last value with `data_complete` at 0; an amount never known is omitted rather than exported as 0. Example alert rules and a Grafana dashboard are included.

**Home Assistant**: MQTT discovery (owner's decision). Home Assistant creates the entities itself, with no custom code to install, and it works when the collector runs on another machine. It requires an MQTT broker.

- One device per household: total due, overdue amount, next due date, and binary sensors for "has overdue bills" and "data incomplete".
- One device per account **and household**, so a login covering two households never mixes their amounts: amount due, next due date, last successful check, and a "needs attention" binary sensor.
- Stale amounts keep their last value and set "data incomplete". Amounts never known are unavailable. MQTT supports authentication and TLS.
- A native HACS integration is out of scope for v1.

## 4. Connectors

None of these interfaces is an official public API. All can change without notice. Each connector starts with a **discovery step** using the owner's account, producing redacted test fixtures and confirming the field meanings below.

### 4.1 PPC Energie

- **Source**: the myPPC mobile app's SOAP service, `POST https://myppc.ppcenergy.ro/me/rfc`. Confirmed with one account on 2026-12-23; see `docs/discovery/ppc.md`.
- **Sign-in**: `GetToken` with email and password returns a token and its lifetime. When it expires, the connector signs in again. A lifetime is never trusted for more than a day.
- **Data**: `ConsumptionLocationsAssociatedV2` for locations, `InvoicesListV4` per location for bills, `OnlinePaymentsListV2` for outstanding documents and balances.
- **Status**: outstanding documents are matched to bills by document ID. The reference code treats a bill absent from that list as paid. We do so only when the outstanding call succeeded and was read in full, and only for a bill issued more than three days ago; this is the one connector-level exception to "absence does not mean paid", reported as an explicit remaining amount of 0. Discovery supports the rule only weakly. A document for which there is no bill goes to the address with the lowest ID among those with its payment code, so with a shared code it may show at the wrong one until its bill appears. A document with a balance above 0 that fits no address makes the report incomplete; one of 0 or a credit hides no debt and is ignored.
- **Not yet confirmed**: how the reply looks when nothing is unpaid, and several addresses. A reply without its list is an error, never "nothing owed".
- **Risks**: the site is behind Imperva bot protection. The service answered an anonymous request, but a real login may behave differently.
- **Person needed**: only if the password changes.

### 4.2 Engie Romania

- **Source**: the MyENGIE app's JSON API at `gwss.engie.ro/myservices`, the only host. Reading confirmed with one account on 2026-12-23, but the refresh was refused; see `docs/discovery/engie.md`.
- **Sign-in**: `POST /v1/login` with username and password returns access and refresh tokens, lasting about two hours by default. Discovery found the refresh refused, so the connector uses a token for 90 minutes and then signs in again.
- **Data**: `/v1/placesofconsumption` and its divisions for locations and contract accounts; `/v1/invoices/history-only/{poc}` for the bills of the last 365 days; `/v1/invoices/ballance-details` (the provider's spelling) for balances.
- **Status**: the reference code accepts many alternative field names, a sign that the response shape is not settled. Discovery found one remaining amount per bill, `unpaid`, which is 0 for paid bills; a bill without it stays `unknown`. The balance equalled the unpaid bills and is only a cross-check: a higher balance than the bills name makes a report with several addresses incomplete, a lower one is a credit. With several addresses, a complete report gives a balance of 0 to each address that has no bill owed or of unknown amount, also one whose bills are all settled, which ends a balance kept from the time of a single address. A fraction in the answer is read as an exact decimal and accepted if it is a whole number of bani. An unpaid bill older than the history comes from the balance details only, so after payment it is on no list and stays counted until the owner marks it.
- **Not yet confirmed**: electricity, and several addresses.
- **Risks**: the website uses reCAPTCHA, though the app login in the reference code does not. Gas and electricity must not be counted twice when they share a balance.
- **Person needed**: only if the password changes.

### 4.3 Digi

- **Source**: server-rendered pages at `www.digi.ro/my-account/invoices`, plus a detail request per bill. There is no JSON API for the bills. Confirmed with one account on 2026-12-25; see `docs/discovery/digi.md`.
- **Sign-in**: guided, in the dashboard: email and password, choose where the code goes (SMS or email), type the code, and choose an address if asked. The connector keeps the session cookies, not the password.
- **Data**: address, bill ID, issue and due dates and amount from the list; number, total, remaining amount and status from the details. At most 40 requests a check; an address whose current bills were not all read is left out and the check is partial.
- **Status**: every current bill from its details. A bill under the paid ones is paid; the newest three of them, and any that the layout of the page does not prove to be paid, are compared with their details.
- **Session**: one cookie lives for 90 days. When the session ends, the account becomes `action_required`; the connector never makes Digi send a code by itself.
- **Not yet confirmed**: an unpaid bill (its form is known from an open-source project only), the due date's form, codes by email and several addresses.
- **Risks**: HTML changes, and an invisible reCAPTCHA is on the login page. A captcha that is asked for is `blocked`.
- **Person needed**: about every three months.

### 4.4 Vodafone Romania

- **Source**: the JSON API behind `vodafone.ro`, at `authprime.vodafone.ro`. Confirmed with one login with two services on 2026-12-25 and 2026-12-28; see `docs/discovery/vodafone.md`.
- **Sign-in**: the owner signs in with a normal browser and pastes the two session tokens into the dashboard, following instructions there. No password is asked for.
- **One service for each sign-in**: Vodafone remembers the selected service for each session and answers for that one only. So each billing account is an account of its own here, with its own sign-in, and the connector never selects a service. A session that answers for another billing account than at its sign-in is `action_required`. A billing account of the login that no account reads is named to the owner.
- **Tokens**: each renewal replaces both tokens. The new pair is saved before any other request; losing it means signing in again. The browser must not use the session afterwards, as both would compete for the same tokens.
- **Data**: `userinfo` for the selected billing account, `contact-roles` for the others, `customerBill` for the bills and the balance.
- **What is owed**: the balance of the billing account, counted from the newest bill back. `leftToPay` and `paymentStatus` do not say whether a bill is paid. The balance may not yet include a bill of the last 3 days, so such a bill is counted with and without, and only what comes out the same is known. More than 10 such bills in one answer is `format_changed`. Without any bill the check is partial, as nothing says what is owed.
- **Not yet confirmed**: an account with nothing owed, with a credit or without bills, whether the balance does lag, and pauses between renewals of more than 4 hours.
- **Risks**: the lifetime of the refresh token is unknown. The app renews every 30 minutes; users are warned that a sleeping machine may lose the session.
- **Person needed**: at setup, and whenever the session is lost.

### 4.5 Telekom Romania Mobile

- **Situation**: the owner's bills are in the Telekom MyAccount mobile app. Vodafone absorbed the company, and Telekom says invoices in the TKRM series are issued by Vodafone from 1 July 2026. Migration is gradual, so this portal may be retired.
- **Source**: MyAccount also has a web version at `mobile.telekom.ro`. Telekom's help pages describe a "Factura mea" section with the last 6 bills, for accounts linked to an active phone number. **[unverified]**
- **Sign-in**: email and password, according to the same help pages. No existing connector code was found.
- **Main risk**: the site is behind Imperva, which answered our simple automated request with a challenge page instead of the portal. The app may use a separate interface without this, as PPC's does.
- **Discovery, in order**:
  1. Sign in to the web version with a normal browser and see which requests return the bills.
  2. If automated requests are refused, look at the interface used by the app (`ro.telekom.myaccount`).
  3. If neither works without defeating bot protection, park the provider or consider bill emails.
- **Data and status**: to be confirmed. Only 6 bills are available, so older history comes from our own database.
- **Order**: after Vodafone. If the owner is migrated to My Vodafone first, the bills move to that connector and this one is not built. Bills already collected are kept.

### 4.6 BC Stars (plata-club.ro)

- **Source**: `bcstars.plata-club.ro`, a Next.js site. The platform appears to host multiple clubs by subdomain, so the connector is named `plata_club` and takes the club name as a setting, restricted to a single valid subdomain of `plata-club.ro`.
- **Sign-in**: email and password form; no captcha seen on the public page. Its hidden form fields can change on each deployment, so they are read fresh before every login.
- **Data and status**: unknown until discovery with an account.
- **Order**: last, and only if the subscription is still active.

## 5. Quality pipeline

GitHub Actions, with the same checks available locally through one command (`nox`), on Windows and Linux.

| Requirement | Check | Blocks merge when |
|---|---|---|
| Code quality | Ruff lint and format, mypy strict | Any error |
| Tests | pytest with recorded, redacted fixtures | Any failure, or coverage below 85% (95% for vault and status rules) |
| Known bugs | Ruff bug-pattern rules; `release-blocker` issues | Any finding; an open blocker stops a release |
| Static analysis | CodeQL and Semgrep | High-severity finding |
| Complexity | Ruff complexity rule | A function exceeds 10 |
| Security issues | Bandit, plus Gitleaks over full history | Medium or higher finding; any secret |
| Dependencies | pip-audit, dependency review, Dependabot | Known vulnerability with a fix available |
| Image | Hadolint and Grype, with an SBOM | High or critical vulnerability with a fix available |
| Builds | Wheel install on Windows and Linux; amd64 and arm64 image, with start-up test | Any failure |
| Documentation | Strict MkDocs build, link check, docstring coverage; reviewer checklist | Build failure, broken internal link, or unchecked review item |

- Vulnerabilities without a fix need a written exception with an owner and expiry date.
- A nightly run repeats dependency and image scans, as new vulnerabilities appear without code changes.
- Actions are pinned by commit hash with minimal permissions. Pull requests from forks get no secrets.
- CI never contacts providers. Releases are signed and include the SBOM.
- CodeQL is free for public repositories. While private, Semgrep covers this row unless GitHub's paid code security is enabled.

**Image**: slim base pinned by digest, non-root user, read-only filesystem, all capabilities dropped, writable data volume only.

## 6. Security review at every milestone

A milestone is not complete until these are done:

1. Update the threat model for new features.
2. Automated tests against a running instance: an authenticated OWASP ZAP scan and API fuzzing with Schemathesis.
3. Manual penetration tests using relevant OWASP ASVS Level 2 items: sign-in, sessions, CSRF, injection through provider data, request forgery, secret leakage in logs, errors, metrics and backups, and container escape paths.
4. A report in `docs/security/`. Critical and high findings block the milestone; medium ones need a fix or a dated exception.

Tests run only against our own instance with simulated providers. **Provider systems are never scanned or attacked.** These reviews are done by the project itself; an independent review before 1.0 is recommended but not assumed.

## 7. Testing

- Core rules: unit and property-based tests for money, dates, status and totals.
- Connectors: a shared contract test suite against a simulated provider, including expired sessions, malformed pages and partial failures.
- The real providers together through the whole application (pages, scheduler, keep-alive, database, HTTP host restrictions, a clock of its own), with only the network replaced by invented replies: `tests/test_real_providers.py`.
- A `capture` command records an owner's responses locally and redacts them by allowlist. A person reviews every fixture before it is committed.
- Live checks are manual, opt-in and never in CI.

## 8. Milestones

Each ends with the section 6 review. By the owner's decision of 2026-12-25, M4 is built before M3.

| Milestone | Delivers |
|---|---|
| M1 Foundation | Repo, pipeline, data model, vault, scheduler, simulated connector, basic dashboard, both build types |
| M2 First real data | PPC and Engie, multiple households, complete overview |
| M3 Outputs | Prometheus, REST API, Home Assistant over MQTT |
| M4 Interactive sign-in | Digi, then Vodafone with keep-alive |
| M5 Remaining providers | Telekom, then BC Stars if still needed |
| M6 Public release | Contributor guide, connector tutorial, security policy, signed 1.0 |

PPC and Engie discovery can run at the start of M1, so a dead end is found before the core is built around it. If one fails, the fallback is importing a browser session, as for Vodafone; if that fails too, Digi moves into M2 and the provider is parked. Reading bill emails would be a separate design, since it needs mailbox access rather than a provider login.

## 9. Open source

- MIT licence **[call]**, matching the reusable reference projects.
- Code adapted from `HAForgeLabs/utilitati_romania`, `mbaciu/ha-digi-ro` or `RazvanR1/Vodafone` keeps its copyright notices in `THIRD_PARTY_NOTICES`. `cnecrea/myengie` and `cnecrea/digi` are proprietary and `nightfitth/facturi-romania` is GPL-3; no code is copied from them.
- The README states that the project is unofficial, that provider terms may restrict automated access, and that users should connect only accounts they are authorised to use.
- The repository stays private until the owner decides to publish it. History is scanned for secrets and personal data first.

## 10. Left to the builder

Module layout, library versions, exact database schema, visual styling, retry timings within the limits above, and MQTT topic names.
