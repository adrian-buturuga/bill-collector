# Threat model

What an attacker could want from Bill Collector, from where, and what stands in the way. It is
updated at every milestone. This version is for milestone M1, which knows only invented providers.

## What is worth protecting

| Asset | Where it is | Protection |
| --- | --- | --- |
| Provider passwords, cookies and tokens | database, column `sealed` | AES-256-GCM, bound to the account and the kind of secret |
| The encryption key | system keychain or a file of its own | never in the data folder; access check on Linux |
| Bills, addresses, household names | database | file permissions only; **not encrypted** |
| The administrator password | database | Argon2 hash |
| Sessions of the page | database, as hashes; cookie in the browser | `HttpOnly`, `SameSite=Strict`, end at sign-out and at a new password |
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
- **What remains:** a provider can show wrong bills. Nothing can prove an amount.

### A stolen backup

*Wants* provider passwords, or the content.

- The secrets are useless without the key, and the key is never in a backup.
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

## Not defended against

- Somebody who controls the computer or the container host.
- Malware in the owner's browser.
- A provider that blocks the account because of automated access.
