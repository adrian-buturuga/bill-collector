# M4 Digi and Vodafone Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The owner's Digi and Vodafone bills appear beside PPC and Engie, with a sign-in that needs a person as rarely as possible and never sends a text message by itself.

**Architecture:** Two connectors behind the existing `Connector` protocol. Digi reads web pages with a cookie session that begins with an SMS or email code. Vodafone uses the JSON interface of its website with a pair of tokens the owner copies from their browser, which the existing keep-alive job renews. Discovery with the owner's accounts comes first, because neither has been seen by us.

**Tech Stack:** As in M2. No new runtime dependency: pages are read with `html.parser` of the standard library.

**Spec:** `docs/superpowers/specs/2026-12-23-bill-collector-design.md`, sections 3.3-3.6, 4.3, 4.4, 6. References, both MIT: [mbaciu/ha-digi-ro](https://github.com/mbaciu/ha-digi-ro) at `75af4a4`, [RazvanR1/Vodafone](https://github.com/RazvanR1/Vodafone) at `de577ff`.

**Order:** The owner put this before M3 (outputs) on 2026-12-25.

**Not in M4:** Telekom, BC Stars (M5); Prometheus, API, MQTT (M3); PDF downloads; Vodafone usage and plans; any payment.

## Global Constraints

- Everything under Global Constraints in `docs/superpowers/plans/2026-12-24-m2-ppc-engie.md` still applies. Only the owner contacts Digi or Vodafone, in Tasks 2 and 9.
- Every command that runs the app sets `BILL_COLLECTOR_DATA_DIR` and `BILL_COLLECTOR_KEY_FILE` to scratch paths. Nobody touches port 8080, `../bill-collector-app` or its data folder.
- **Bot protection is never worked around**: no solved captcha, no imitation of a browser's fingerprint, no rotating addresses. If a provider refuses the program, the result is `BLOCKED` and the provider is parked.
- **No text message without a click.** A code is requested only by the form the owner sends, once for each click. No check, keep-alive, retry or restart can request one.
- The Digi password is used for the sign-in and forgotten. The Vodafone password is never asked for.
- A bill is paid only if the provider says so or its remaining amount is 0. A page or answer that is not recognised is `FORMAT_CHANGED`, never "no bills".
- Code adapted from the references is named in `THIRD_PARTY_NOTICES.md` with their notices, also those that ha-digi-ro passes on.

## Review Focus

1. Digi's archived bills have no ID in their row; the reference matches rows and IDs by position. One bill more or less in either list would give a bill another one's amount (Task 6).
2. The app is stopped, or the network fails, in the middle of a Vodafone refresh: the old pair may be spent and the new one lost. The owner is asked to sign in; nothing is shown as paid (Task 7).
3. The browser stays signed in to Vodafone and renews the same tokens: the app must say what happened instead of only "sign in again" (Task 7).
4. Digi's session ends: the account pauses, the bills stay in the totals with their age, and no code is sent (Task 6).
5. Digi's login page contains a captcha script although none is asked for: that alone is not "blocked" (Task 3).

---

### Task 1: Discovery scripts

**Files:**
- Create: `tools/discovery/digi.py`, `tools/discovery/vodafone.py`, `src/bill_collector/connectors/pages.py` (the parser only)
- Modify: `tools/discovery/common.py`, `tools/discovery/shape.py`, `docs/discovery/README.md`, `THIRD_PARTY_NOTICES.md`
- Test: `tests/tools/test_discovery.py`, `tests/connectors/test_page_reader.py`

**Interfaces:**
- Produces: `discovery-output/digi-<date>.json`, `discovery-output/vodafone-<date>.json`, with the redaction rules of M1: field names, types, counts, yes/no facts and known status words only. For pages: tag names, class names and attribute names of the bill lists, never text or values.

- `pages.parse(text: str) -> Element`; `Element(tag, attributes: dict[str, str], children, text)`, `find_all(tag=None, cls=None, **attributes) -> list[Element]`; at most 200,000 elements, depth 200, linear time. A hostile page of 5 MB takes under 5 seconds.

- [ ] **Step 1: Failing tests** against invented replies: a run signs in once, asks for at most one code, makes at most 40 requests and stops at the first refusal; the output holds none of the invented names, addresses, phone numbers, amounts, IDs, cookies or tokens, also where the page puts them into attribute values or class names.
- [ ] **Step 2: Implement `digi.py`.** It asks for email, password, where to send the code, and the code. It records these facts:
  - whether a captcha was asked for, and the steps after the password
  - number of current and archived rows, of IDs in `client-invoices-cfg`, and whether both agree
  - of up to 3 archived and all current bills: whether the details name the same number, date and amount as the row; whether what is left is 0 for all archived ones; the status words
  - number of addresses, whether address keys look like an ID or are made from the address
  - names and lifetimes of the cookies, without values
- [ ] **Step 3: Implement `vodafone.py`.** The owner pastes the token text into a hidden prompt. The script renews the pair once and reads the bills. It records:
  - number of billing accounts, how each was found, and which refused
  - of the bills: which fields are there, units, status words, whether `leftToPay` agrees with `paymentStatus`, how many are open
  - the lifetime of both tokens, if they carry one
- [ ] **Step 4: `vodafone.py --how-long`**, optional: keeps the tokens in memory only and renews after 1, 2, 4 and 8 hours, stopping at the first refusal. It prints the longest pause that worked.
- [ ] **Step 5: Gate, commit** `feat: discovery scripts for Digi and Vodafone`

### Task 2: Discovery (the owner)

Tasks 3 to 5 go on meanwhile.

- [ ] **Step 1: Ask the owner** to run each script once, in their own terminal, and to look through the results before anybody reads them. Digi sends them one code. For Vodafone they sign in with their browser, copy the tokens and close the tab without signing out.
- [ ] **Step 2: Ask** how many unpaid bills each provider shows, what they have with each (internet, mobile, television), whether Telekom bills are visible in My Vodafone, and, if they agree, for a run of `--how-long` overnight.
- [ ] **Step 3: Write `docs/discovery/digi.md` and `docs/discovery/vodafone.md`**, each with a decision, go or park, and without counts or other details about the owner's accounts. Amend Tasks 6 and 7 with what was found. A provider that is parked does not hold up the other.

### Task 3: Shared parts

**Files:**
- Create: `src/bill_collector/storage/migrations/versions/0005_login_attempts.py`
- Modify: `src/bill_collector/connectors/{base,http,pages}.py`, `src/bill_collector/{attempts,runner,cli}.py`, `src/bill_collector/storage/{tables,repo}.py`, `tests/connectors/contract.py`
- Test: `tests/connectors/test_page_reader.py`, `tests/connectors/test_http.py`, `tests/test_attempts.py`, `tests/storage/test_repo.py`

**Interfaces:**
- `send(..., own_page: Callable[[str], bool] | None = None)`: a page for which it is true is the one this step expects, recognised by its parsed structure and never by words in its text; it is accepted even if it contains the word captcha or a mark of Imperva or Cloudflare. Every other page with one of these is `BLOCKED`.
- `pages.cookies(client) -> list[dict]` and `pages.restore(client, cookies, hosts)`: name, value, domain, path, expiry; a cookie for another host is dropped.
- `Attempts(clock, repo)`: the count survives a restart. Table `login_attempt`: `account_id`, `at`, `failed`; rows older than 24 hours are deleted.

- [ ] **Step 1: Failing tests** for each interface: a login page with `recaptcha` is returned with `own_page` and `BLOCKED` without it; after 8 attempts and a restart the ninth is refused; a clock set back neither frees nor blocks for longer than 24 hours.
- [ ] **Step 2: Implement; the contract tests** gain a connector that reads pages. **Step 3: Gate, commit** `feat: shared parts for providers with web pages`

### Task 4: Guided sign-in for real providers

**Files:**
- Create: `src/bill_collector/web/signin_pages.py`
- Modify: `src/bill_collector/web/signin.py` (keeps the flow; routes and forms move out), `src/bill_collector/connectors/{base,simulated}.py`, `src/bill_collector/web/templates/account_signin.html`, `src/bill_collector/web/i18n/{en,ro}.json`
- Test: `tests/web/test_signin.py`, `tests/connectors/test_simulated.py`

**Interfaces:**
- `Manifest.keeps_credentials: bool = True`. If false, fields marked secret are never written to the database; the others are, so that the form is filled in next time.
- `Manifest.instructions_key: str | None`: steps shown above the form.
- `Challenge.kind == "paste"` takes up to 16,000 characters.
- A connector without fields goes straight to its first question. Only a request that sends a password, a code or tokens counts as an attempt.

- [ ] **Step 1: Split `signin.py`** without any change in behaviour; its tests stay as they are. Commit `refactor: split the guided sign-in`.
- [ ] **Step 2: Failing tests**: with `keeps_credentials=False` the password is in no table, backup, log or page after success, failure, timeout and restart; "Send the code" pressed twice sends one; a wrong code can be corrected twice without a new one; asking for another code needs a click of its own, waits 60 seconds and counts; pasted text of 16,000 characters arrives whole, is never shown again and is not kept by the browser's form history.
- [ ] **Step 3: Implement**, with one simulated provider that behaves like Digi and one like Vodafone. **Step 4: Gate, commit** `feat: sign-in with codes and pasted tokens`

### Task 5: Keeping a session alive

**Files:**
- Modify: `src/bill_collector/{scheduler,runner}.py`, `src/bill_collector/web/{pages,present}.py`, `src/bill_collector/web/templates/health.html`, `src/bill_collector/web/i18n/{en,ro}.json`
- Test: `tests/test_scheduler.py`, `tests/test_runner.py`, `tests/web/test_pages.py`

**Interfaces:**
- After a keep-alive that failed as `PROVIDER_UNAVAILABLE`, the next one comes after 5 minutes, then 10, 20 and so on up to the interval of the connector.
- `Health` shows when the session was last renewed, and that an account signs out if the computer sleeps for long.
- `runner.check` renews first if the session is older than the interval, so that the daily check does not begin with a refusal. Both only for connectors that declare a keep-alive.

- [ ] **Step 1: Failing tests**: a computer asleep for 3 hours renews within one tick after waking; an outage of 40 minutes with an interval of 30 loses no turn; `rate_limited` and `blocked` keep their pause of 6 hours; a check and a keep-alive never run at once for one account; renewing 48 times a day writes no more than one log line a day while all is well, and creates no check runs.
- [ ] **Step 2: Kill the process** at each point of a renewal, in a real child process: afterwards either pair is in the database, or the account waits for its owner; never a broken row.
- [ ] **Step 3: Implement. Step 4: Gate, commit** `feat: steadier session renewal`

### Task 6: Digi

Starts when `docs/discovery/digi.md` says go.

**Files:**
- Create: `src/bill_collector/connectors/digi.py`
- Modify: `src/bill_collector/connectors/registry.py`, `src/bill_collector/web/i18n/{en,ro}.json`, `THIRD_PARTY_NOTICES.md`
- Test: `tests/connectors/test_digi.py`

**Interfaces:**
- Produces: `DigiConnector`, manifest `id="digi"`, `name="Digi"`, hosts `{"www.digi.ro"}`, fields `username` and `password` (secret), `interactive_login=True`, `keeps_credentials=False`. Session: the cookies and nothing else.
- Requests: `POST /auth/login`, `POST /api-post-2fa-send-code`, `POST /api-post-2fa-validate-code`, `GET /auth/address-select`, `POST /store/address-confirm-existing`, `GET /my-account/invoices`, `POST /my-account/invoices/details`.

**Found in discovery** (`docs/discovery/digi.md`; it comes before the steps below where they differ):
- No unpaid bill was seen, and then the page has no "Facturi curente" section. That is accepted only if "Facturi achitate" is there and the configuration has exactly as many IDs as that section has rows. One ID more, or a current row that cannot be read, is `FORMAT_CHANGED`, never "nothing to pay".
- With current rows, the configuration without their IDs must have as many as the archive has rows.
- Accepted amounts: decimal point, two decimals, currency. Accepted dates: `dd-mm-yyyy`. Anything else is `FORMAT_CHANGED`. The exception is the due date, whose form was not seen: if it cannot be read, the bill stays listed as unpaid without a due date.
- A row and its details are compared by date and amount. The bill number is only in the title of the details.
- `/auth/address-select` may redirect onwards; then there is nothing to choose. The answer to the request for a code is not JSON; the one to the check of the code is (`success`, `message`).
- The sign-in page always loads an invisible captcha. Only one that is asked for is `BLOCKED`.
- `Challenge.sends_code` is set on the choice of phone or email, and a test asserts it.

- [ ] **Step 1: Failing contract and flow tests**: password, choice of phone or email, code, address if asked; one address or one phone is still confirmed by the owner's click before anything is sent; a wrong password, a wrong code and a page that is none of these are told apart; a captcha that is asked for is `BLOCKED`, with a text that says what it means.
- [ ] **Step 2: Failing tests for the bills**
  - Under "Facturi curente" the row names the ID; the details give total, what is left and status. If the amount of the row and of the details differ, that is `FORMAT_CHANGED`.
  - Under "Facturi achitate" a bill is explicitly paid. **An ID is taken from the configuration by position only if both lists have the same length and the details of the newest archived bill agree with its row**; otherwise `FORMAT_CHANGED`. If discovery shows a better key, use that instead.
  - Missing section, missing configuration, no bill in either list: an error, unless the page has the form that discovery showed for "no bills".
  - `1.234,56 LEI`, `1234.56`, `12,5` and `125` : only a form that discovery has shown is accepted. A whole number is never guessed to be bani.
  - At most 40 requests; beyond that the snapshot is not complete.
- [ ] **Step 3: Failing tests for the session**: cookies are saved after each check, because their expiry moves on; a redirect to `/auth/` raises `SessionExpired`, the account waits for its owner, its bills stay, and no request to the code address is made.
- [ ] **Step 4: Implement. Step 5: Gate, commit** `feat: Digi connector`

### Task 7: Vodafone connector

`docs/discovery/vodafone.md` says go. Read it first: it replaces what the reference project does.

**Files:**
- Create: `src/bill_collector/connectors/vodafone.py`
- Modify: `src/bill_collector/connectors/{base,registry}.py`, `src/bill_collector/web/i18n/{en,ro}.json`, `THIRD_PARTY_NOTICES.md`, `tools/discovery/vodafone_two.py` (one message)
- Test: `tests/connectors/test_vodafone.py`, `tests/tools/`

**Interfaces:**
- Produces: `VodafoneConnector`, manifest `id="vodafone"`, `name="Vodafone"`, hosts `{"authprime.vodafone.ro"}`, no fields, `interactive_login=True`, `keep_alive=timedelta(minutes=30)`, `unique_bill_ids=True`. Session: `access`, `refresh`, `account` (the `vfOdsBan` at sign-in).
- Produces: `Snapshot.other_accounts: tuple[str, ...] | None = None`: provider IDs of billing accounts that the login has and this sign-in does not read; `None` means not told. Task 7b uses it.
- Requests: `POST /dxl-aws-sso/refresh/shopcbuweb` with `{accessToken, refreshToken}`, `GET /dxl-shop-cbu-customer/userinfo`, `GET /dxl-identity-selector/contact-roles?skipCache=true`, `GET /dxl-ebill/api/customerBill?banId=`. Never one that selects a service.

- [ ] **Step 1: Failing tests for the sign-in.** The page tells the owner, one step a line: open a private window and sign in at vodafone.ro; select the service this account is for; copy with the shown command; close the window without signing out; paste here. It says that each service needs an account of its own in the app, that `undefined` in the console is normal, and that nobody else should ever be given this text. JSON with `accessToken` and `refreshToken`, also inside `baseSSO`, is accepted; anything else is refused without repeating it. The pair is renewed at once, the new one is saved before the next request, and `userinfo` gives `account`; without `vfOdsBan` it is `FORMAT_CHANGED`.
- [ ] **Step 2: Failing tests for renewing.** A refusal is `SessionExpired`, and the text names the likely reasons: a browser that was still signed in, or a computer that was off for long. An outage is not a refusal. An answer with one token is `FORMAT_CHANGED` and the old pair stays. `account` survives every renewal.
- [ ] **Step 3: Failing tests for the selected service.** `userinfo` is read before and after the bills. If either names another billing account than the session, nothing is stored and the error is `ACTION_REQUIRED` with a text of its own: another service was selected in that session, sign in again for this one.
- [ ] **Step 4: Failing tests for the bills.** One location, ID `account`, labelled with its last 4 digits.
  - All bills must give the same balance, one entry, in `lei`, and `leftToPay` must be min(`amountDue`, balance), or max(0, that) if the balance is negative. Anything else is `FORMAT_CHANGED`.
  - The balance is spread over the bills from the newest back: each bill's remaining amount is min(its total, what is left of the balance). `paymentStatus` is never used, and `explicitly_paid` is never set.
  - The balance is also reported on the location, as the Engie connector does, so that a balance above the listed bills shows as incomplete through the existing rule.
  - A balance of 0 or below means that all listed bills are paid, except one issued in the last 3 days, whose remaining amount is unknown, as at PPC.
  - The same bill ID twice in the answer counts once if both are equal, else `FORMAT_CHANGED`.
  - An empty list of bills: the location is left out and the snapshot is not `complete`, because nothing says what is owed.
- [ ] **Step 5: Failing tests for the other accounts.** `other_accounts` holds `ban.crmBanFaId` of each `BAN` entry of `contact-roles` except `account`. If that request is refused or not understood, or an entry has no number, it is `None` and the bills are still stored. If the list does not contain `account` itself, it is `None` too.
- [ ] **Step 6: The message of `vodafone.py --two` for equal pairs** says to sign in separately for each service and to start the script again.
- [ ] **Step 7: Implement. Gate, commit** `feat: Vodafone connector`

### Task 7b: Services that are missing or connected twice

**Files:**
- Modify: `src/bill_collector/{runner,overview}.py`, `src/bill_collector/storage/repo.py`, `src/bill_collector/connectors/{base,vodafone}.py`, the dashboard and health templates, `web/i18n/{en,ro}.json`
- Test: beside the existing tests of each

**Interfaces:**
- Consumes: `Snapshot.other_accounts`.
- Produces: `Manifest.unique_locations: bool = False` (true for Vodafone): a location ID means the same thing in every account of this connector.
- Storage: the last `other_accounts` that was told, per account, in the existing `meta` table; no migration. It goes when the account is deleted. Backups and restore treat it like the rest.

- [ ] **Step 1: Failing tests, connected twice.** If a check of a connector with `unique_locations` returns a location that another account of the same connector already has, nothing of it is stored, the account gets `ACTION_REQUIRED`, and the text names the other account. So nothing is counted twice, also after signing in again with the wrong service. Deleting the other account frees the location.
- [ ] **Step 2: Failing tests, missing.** If `other_accounts` names one that no account of this connector has as a location, in any household, the dashboard and Health say so with its last 4 digits: a service of this login is not connected, so its bills are not included. Two accounts that name the same missing one give one sentence. It disappears once that service is connected and checked. `None` keeps what was told before.
- [ ] **Step 3: It is a notice, not an error**: totals stay as they are, no account changes its state, and the household filter shows it only where the account that told it is shown.
- [ ] **Step 4: Failing tests, why a check stopped.** The detail key of the last failed check or refused renewal is kept (in `meta`, no migration) and Health and the account's sign-in page show its text from `DETAILS` beside the category: "another service was selected", "this service is already connected as ...", and for a refused renewal the likely reasons. Only fixed keys are stored, never provider text. A later success removes it.
- [ ] **Step 5: Implement. Gate, commit** `feat: say when a service is missing or connected twice`

### Task 8: Through the whole application, and documentation

**Files:**
- Modify: `tests/test_real_providers.py`, `docs/{connectors,install,docker,index,security,threat-model}.md`, `README.md`, spec sections 3.4-3.6, 4.3, 4.4 and 8

- [ ] **Step 1: Failing end-to-end test** with invented replies, four providers in two households, through the pages: sign in to each, three days of checks with a night of keep-alives, Digi's session ends on the third. Totals per household and overall are asserted each day.
- [ ] **Step 2: Fix what this shows. Document** both sign-ins with their steps, what happens when a session ends, that a computer which is off for long may lose the Vodafone session, that each Vodafone service needs its own sign-in, and that both are unofficial interfaces.
- [ ] **Step 3: Gate, image session, commit** `docs: connect Digi and Vodafone`

### Task 9: First real check (the owner)

- [ ] **Step 1: Give the owner** the steps to bring their copy to this version, with a backup first, and to add both accounts.
- [ ] **Step 2: They report** whether the sign-ins worked, whether the number of unpaid bills, amounts and due dates match the providers' own pages, and, after two days, whether both still say "Working". No amounts, numbers, codes or tokens in the chat.
- [ ] **Step 3: Correct what this shows; update the documentation** to exactly what was confirmed.

### Task 10: Security review of M4

- [ ] **Step 1: All checks**: gate, image, scan, secrets, semgrep, hadolint, actionlint, wheel and dast, independent ones side by side.
- [ ] **Step 2: Penetration test** of throwaway instances: hostile pages and answers, cookies for other hosts, redirects out of the allowed hosts, tokens and codes in logs, errors, backups, browser history and memory of the page, ways to make the app send codes, one sign-in used for another account.
- [ ] **Step 3: Review of the whole milestone** on the most capable model, one round of fixes, one check of these.
- [ ] **Step 4: `docs/security/2026-m4-review.md`**, threat model, commit `docs: results of the fourth security review`

---

## Carried forward, not in this plan

- M3 comes next. Its migration is then `0006`.
- M3, first task: the link to a sign-in page is still labelled "Accounts".
- M2, waiting for the owner: a daily check seen on its own date, and a paid PPC bill that turns to "Paid".
- M5: Telekom, unless its bills are found in My Vodafone; then BC Stars, if still used.
