# Threat model

What an attacker could want from Bill Collector, from where, and what stands in the way. It is
updated as the program grows. It covers the connections to PPC Energie, Engie Romania, Digi and
Vodafone.

## What is worth protecting

| Asset | Where it is | Protection |
| --- | --- | --- |
| Provider passwords, cookies and tokens | database, column `sealed` | AES-256-GCM, bound to the account and the kind of secret |
| The encryption key | system keychain or a file of its own | never in the data folder; access check on Linux |
| Bills, addresses, household names | database | file permissions only; **not encrypted** |
| Vodafone billing account numbers | database: the bills' location, and notes in the table `meta` | file permissions only; **not encrypted** |
| The administrator password | database | Argon2 hash |
| Sessions of the page | database, as hashes; cookie in the browser | `HttpOnly`, `SameSite=Strict`; end at sign-out, at a new password, after 12 hours without use and after 7 days |
| Good standing at the providers | outside | limits on checks and sign-ins, no repeated sign-in after a refusal |
| The published program | repository and image | pinned actions and images, scans, signed image |

## Ways in

| Entry point | Who can reach it |
| --- | --- |
| Web page on port 8080 | by default this computer only; the network if the owner opens it |
| `/setup`, `/signin`, `/healthz` | as above, without signing in |
| Answers of providers | whoever controls the provider or, without TLS checks, the network |
| Command line and data folder | users of the computer |
| Backup files | whoever gets hold of a copy |
| Dependencies, base image, pull requests | their authors |

## Trust boundaries

1. **Browser to application.** Nothing in a request is trusted before the checks of host, session
   and CSRF token.
2. **Reverse proxy to application.** `X-Forwarded-For` counts only from a proxy that is configured.
3. **Application to provider.** Provider text is data. Only HTTPS, only the hosts of the connector.
4. **Process to storage.** Secrets are encrypted before they are written. The key is elsewhere.
5. **Container to host.** The container has no privileges. The host is trusted completely.
6. **Pull request to repository.** Code from a fork runs without secrets.

## Attackers

### On the same network

*Wants* to sign in, read traffic, or stop the service.

- The page listens on `127.0.0.1` unless the owner changes it.
- Setup needs a token of 192 random bits. Wrong passwords are throttled.
- A connection has 20 seconds to finish a request, and there are at most 200.
- **Filling the disk through the log:** messages that a stranger can cause are limited to 10 an hour
  for each kind. In Docker the log has at most 30 MB, and the memory is limited too.
- **What remains without HTTPS:** they can read the password, and they can take the session cookie
  and use it until the session ends. Whoever sits between browser and server can also change the
  pages on their way. Nothing in the program can prevent that; use HTTPS.
- **What remains in any case:** they can hold all 200 connections, or keep sign-in locked for
  browsers that never signed in before.

### Another user or container on the same computer

*Wants* the same, and can reach `127.0.0.1` although nothing is open to the network.

- To the page they are strangers: they need the password, and all limits above count for them.
- Data folder and key file are for the owner only on Linux. On Windows this depends on the folder.
- Other containers see neither the volume nor the key file, unless somebody mounts them.
- **What remains:** root, an administrator, and everybody who may use Docker can read everything.
  Users of the same computer can stop the owner from signing in for a while, as on the network.

### A malicious website open in the owner's browser

*Wants* to act with the owner's session, or to read pages.

- `SameSite=Strict`, a CSRF token for each session, and a check of `Origin`.
- An unknown `Host` is refused, which stops DNS rebinding.
- No framing, no foreign scripts (content security policy), no caching.
- **What remains:** browsers do not separate cookies by port. Another program on the same host name,
  such as `localhost:3000`, receives the session cookie when the owner opens it.

### A compromised provider response

*Wants* to run script in the page, reach other systems, or stop the application.

- All text is escaped, and the content security policy forbids inline script.
- Requests and redirects go only to the hosts of the connector, over verified TLS.
- Size, time and redirects are limited. Broken content is an error of that account only.
- One answer may name at most 200 addresses and 2,000 bills, no amount above 1,000,000,000.00
  in either direction, and no text that the database cannot hold. Anything else is an error, and
  nothing of it is stored. The largest accepted answer keeps the page waiting for about 2 seconds.
- **What remains:** a provider can show wrong bills. Nothing can prove an amount.

### A stolen backup

*Wants* provider passwords, or the content.

- The secrets are useless without the key, and the key is never in a backup.
- A deleted or replaced secret is overwritten in the database (`secure_delete`), so it is not in
  later backups. **What remains:** a database written by an earlier version can still hold the
  encrypted values of deleted secrets in free pages, and the journal beside the database holds
  earlier pages until it is written back.
- **What remains:** bills and addresses are readable. The password hash can be attacked offline.
  Key and backup in the same place protect nothing.

### Restoring a backup that is old, or that somebody changed

*Wants* to get back in, or to get code or false data into the program.

- **An old backup** brings back its password, also one that was changed because somebody knew it.
  `restore` ends every web session, also those in the backup; a file that is copied into place by
  hand brings them back. [After a restore](backup.md#after-a-restore), change the password if
  somebody else may know it.
- **A changed backup** cannot hold secrets that the key does not open, and a saved secret cannot be
  moved to another account. All text in it is escaped like that of a provider.
- **A backup with a trigger, a view, a virtual table, or a table or index of another's making** is
  refused before anything of it runs, and no web session is left in what is restored.
- **What remains:** nothing shows that a backup was changed. It can hold a password that the
  attacker knows, and false bills. The file is also read by SQLite, so a flaw there could be used. Keep
  backups where nobody else can write, and restore only your own.

### A malicious pull request

*Wants* to publish changed code, or steal secrets of the repository.

- Workflows of forks get no secrets and only read. Actions and scanner images are pinned.
- Tests, scans and a review come before a merge. Exceptions for scanners are in two files that a
  reviewer sees; a comment in the code cannot switch the secret scan off.
- **What remains:** the review is done by people and can miss something. A dependency can turn bad
  before anybody has reported it.

## What the connections to real providers add

### Credentials leave the computer

| Provider | Sent | Host | Stored, encrypted |
| --- | --- | --- | --- |
| PPC | email address, password, token | `myppc.ppcenergy.ro` | email address, password, token |
| Engie | email address, password, token | `gwss.engie.ro` | email address, password, token |
| Digi | email address, password, code, cookies | `www.digi.ro` | email address, cookies |
| Vodafone | the two tokens, the billing account number | `authprime.vodafone.ro` | the two tokens, the billing account number |

- Only over HTTPS with the certificate checked, and only to the one host of that connector.
  Proxy settings of the environment are ignored.
- A redirect of a request that carries a password is not followed as it is, so it cannot send the
  password a second time or elsewhere. Within Digi's sign-in pages, the next page is then fetched
  without the password, on the same host only.
- Passwords, cookies and tokens are not logged.
- The Digi password is kept in no database. It is used for the one sign-in.
- **What remains:** the provider, and whoever controls its server, receives the password. So would
  somebody who can issue a certificate that this computer trusts.

### The text copied for Vodafone

The owner copies two tokens out of a browser and pastes them into the page. **They give access to
the whole Vodafone account.**

- The pasted text is not stored or logged. The application renews the tokens at once, so the
  copy cannot be used to sign in here again, and stores only the new pair.
- **What remains:** it is not confirmed whether the copied access token stops working at once
  after the renewal, so the copied text stays dangerous also after the sign-in. Until the sign-in,
  and if it is not completed, the whole text works for whoever reads it from the clipboard, its
  history or a place it was pasted into by mistake. The steps tell the owner to clear the
  clipboard and its history. A page opened to the network without HTTPS sends it in the
  clear. And whoever gets the stored tokens and the key can use the whole account.

### Replies that are hostile, or have changed

- A reply is limited to 5 MB, a silent connection to 30 seconds, and a whole check to 5 minutes. XML with entity
  tricks is refused, a web page of Digi is limited in elements, depth and pieces of text, a Digi
  check makes at most 40 requests, and more than 10 new bills in one Vodafone answer are
  refused. A reply that is not understood, or that holds an error beside empty data, is
  an error: the last good data stays.
- A balance of 0 is only derived from an answer that is complete: for an Engie address with no
  bill owed or unknown, among several. At PPC, an unpaid document that fits no address makes the
  answer incomplete only if its balance is above 0; 0 or a credit hides no debt. At Vodafone,
  whether a bill is paid is worked out from the balance of the account, and a bill of the last
  days is unknown unless the balance says the same with and without it.
- **What remains:** the connections are unofficial and the providers can change them. A changed
  reply that still looks valid could show wrong amounts, or a bill as paid. At PPC in particular,
  "paid" means "no longer on the list of unpaid documents", at Digi "listed as paid", and at
  Vodafone "no longer reached by the balance".

### The account gets locked or blocked

Repeated wrong passwords or too many requests could lock the owner out at the provider.

- One check a day. Vodafone's tokens are also renewed every 30 minutes while the program runs.
- A code by text message or email is asked for only by a form that the owner sends; no check,
  retry, renewal or restart can ask Digi for one. A further code is asked for no sooner than a
  minute after the last and counts towards the limit below.
- After an outage a check is repeated up to three times within about an hour; after an
  answer that was not understood, or not complete, once, 5 minutes later. A repeat sends the
  password only if no sign-in still works, so a provider whose sign-in is down gets it four times
  that morning. A refused or unclear sign-in pauses the account until the owner acts.
- The password of an account is sent at most 3 times in 15 minutes and 8 times in 24 hours, and
  "Check now" works at most once in 15 minutes. After a provider refuses requests, nothing is
  sent to it automatically for at least 6 hours.
- For Vodafone the same limit counts sign-ins, not pasted texts: a text that is refused may be
  replaced twice within one sign-in, so up to 9 texts in 15 minutes and 24 in 24 hours are sent.
- **What remains:** the limits of the providers are not known. The same login added as two
  accounts, or used in another program, is counted apart. A clock that is set ahead ends the wait
  early, and if it was up to a day ahead when a password was sent, the wait can last up to 48
  hours. A sign-in made with a clock more than a day ahead can cause a second wait when real time
  reaches it, and a sign-in made then forgets that account's earlier ones. A provider may block
  the account for automated access at all.

## Not defended against

- Somebody who controls the computer or the container host.
- Malware in the owner's browser.
- A provider that blocks the account because of automated access.
