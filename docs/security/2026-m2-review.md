# Security review of milestone M2

December 2026. M2 adds the connections to PPC and Engie. State: branch for M2, with the fixes
named below.

!!! warning "This was not an independent review"
    AI agents of this project built the application, and AI agents of this project reviewed and
    attacked it. No outside party took part. It can be blind to its own mistakes. A review by
    somebody else before version 1.0 is recommended.

## Result

No critical, high or medium finding in the application. Three low findings of the penetration
test are fixed. One limit that a restart resets is accepted. Of the low findings of
[M1](2026-m1-review.md) one is still open and one remains in part. The base image still has high or critical vulnerabilities
without a fix, accepted until a date.

## Scope and method

Only throwaway instances with invented data were tested, on `127.0.0.1` or on Docker networks of
their own. No real provider was contacted: the real connectors were run against invented and
hostile replies inside the process, and the scans of the running application used the invented
provider.

| Part | How |
| --- | --- |
| Threats | [Threat model](../threat-model.md) |
| By hand | the real connectors against hostile replies, forged and concurrent requests, the login limit with a shifted clock, changed backup files |
| Code | a review of the whole milestone |
| Scans of the running application | `nox -s dast`: OWASP ZAP and Schemathesis, signed in |
| Scans of code, history and image | Semgrep, Gitleaks, Grype; the image tests |

### Scans

At the state that was tested by hand, two checks failed, and neither showed a vulnerability:

- **Semgrep** reported one finding of high severity: the import of the type `Element` from the XML
  library of Python. All parsing is done by `defusedxml`. The line now carries an exception for
  this one rule, and the rule still fires elsewhere in the same file.
- **The scan of the running application** did not reach the two "stop counting" requests, because
  its data held nothing that could be stopped. It now prepares an address and a balance that can.

With these two fixed, on the code with all fixes, 24 December 2026:

| Check | Result |
| --- | --- |
| `nox -s semgrep` | passed: no finding of high severity, 9 of lower severity about links in templates |
| `nox -s dast`, ZAP | passed: 44 rules sent about 44300 requests; no finding that fails the scan, 5 kinds of remark |
| `nox -s dast`, Schemathesis | passed: 1295 invented requests; all 23 private operations answered, signed in |
| `nox -s image` | passed: 17 tests of the image in containers |
| `nox -s scan` | passed: 131 packages; no high or critical vulnerability without a written exception |
| `nox -s secrets` | passed: no secret in the history |

Schemathesis got only refusals from five changes that were not made with valid input before the scan
either: "check now", "check anyway", "count again", "stop counting" and "sign in anyway". The
automated tests cover them.

## Findings

### M2-P1 A trigger in a changed backup survived the restore (low, fixed)

Whoever could hand the owner a backup file to restore could put a trigger into it. The restore
deletes all web sessions, and such a trigger put one back, which signed its author in without a
password. It then ran on later changes of the data too. It needs a restore of a foreign file by
the owner, which already hands over a password of the attacker's choice.

- **Fix:** before anything of the file is run, its list of tables, indexes, triggers and views is
  compared with what the application itself creates for that revision. Anything else is refused.
  After the sessions are deleted, none may be left.

### M2-P2 A large reply froze the whole page (low, fixed)

A valid reply under the size limit with 28,000 bills stopped all pages for 42 seconds. It takes a
hostile or compromised provider, or a certificate this computer trusts.

- **Fix:** one answer may name at most 200 addresses and 2,000 bills. Storing 2,000 bills takes
  about 2 seconds, during which the page waits.

### M2-P3 Amounts and texts that cannot be stored (low, fixed)

An amount beyond what the database holds, or a text with a lone surrogate, was rejected only by
the handler for unexpected errors. The data was safe. They are now refused as an answer that was
not understood, as are amounts above 1,000,000,000.00.

### M2-L1 A restart forgets the count of sign-ins (low, accepted)

The limit of 3 sign-ins in 15 minutes and 8 in 24 hours is kept in memory. The penetration test
concluded that restarts cannot beat it; that is wrong. A simulated owner who used "Check now" and
restarted the program all day sent the password 24 times in 24 hours. Automatic checks alone
stayed at 4. It takes somebody who can restart the program, and the owner's own clicks. A count
in the database would close it.

### Found by the code review and fixed

These are faults in what the pages say, not ways in:

- A bill whose total a check had raised could still be marked as paid from a page shown before,
  if the remaining amount was unknown.
- An account that waited for the owner to sign in was only said to have had problems.
- A balance kept for an Engie address could warn for ever after a second address appeared, and a
  balance of nothing could make an account "Old data" for ever.

### Low findings of M1

| No. | State at M2 |
| --- | --- |
| M1-4 | **Open, accepted.** Cookies are not separated by port. |
| M1-5 | **In part.** A restore now ends every web session. An older backup still brings back the older password, of the page and of a provider. [After a restore](../backup.md#after-a-restore) says what to do. |
| M1-6 | **Closed.** `NaN` and `Infinity` in a reply of a provider are refused. |

## Vulnerabilities in the image

The exceptions in `security-exceptions.yml` are the same as at M1, with the same expiry dates; see
[the table of M1](2026-m1-review.md#vulnerabilities-in-the-image). No other high or critical
vulnerability was found, with or without a fix.

## What was tried and held

- **Hostile replies.** XML entity bombs, external entities, deep nesting, compressed bombs,
  endless bodies, wrong encodings, redirects, error pages beside data, and markup in every text
  field. Each ended as an error of the account or was shown as plain text.
- **Secrets.** A provider password and token put into replies were in no log, page, database file
  or backup as plain text.
- **Requests.** Every new and changed action refused a request without a session, with a wrong
  token or from a foreign origin, and another account's address or bill.
- **Login limit.** Concurrency, fresh forms, more browsers, "Check anyway" and short sessions did
  not get past it.
- **Restore.** Damaged, newer, foreign-key and path tricks were refused.
- **Outgoing requests** went only to the two hosts, over HTTPS, past any proxy setting.

## Not tested

- **The real providers**: their pages, replies and rate limits. Nothing here says that the
  connections work with them.
- macOS and its Keychain, Linux keyrings, rootless Docker, Podman, SELinux, a real arm64 computer.
- Key rotation and reset with the system keychain by hand, and a real upgrade of an old database
  by the penetration test; the automated tests cover both.
- A real HTTPS proxy and real browsers in this milestone, attacks over days or from many
  computers, the host and the Docker daemon, and the cryptography libraries themselves.
