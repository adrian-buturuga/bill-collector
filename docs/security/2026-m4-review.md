# Security review of milestone M4

December 2026. M4 adds the connections to Digi and Vodafone, sign-ins that need a person, and
sessions that are kept alive. It was built before M3. State: branch for M4, with the fixes named
below.

!!! warning "This was not an independent review"
    AI agents of this project built the application, and AI agents of this project reviewed and
    attacked it. No outside party took part. It can be blind to its own mistakes. A review by
    somebody else before version 1.0 is recommended.

## Result

No critical or high finding in the application. The one medium finding and four of the seven low ones
of the penetration test are fixed. The other three are accepted, as are two low ones that the
check of the fixes found. The base image still has high or critical vulnerabilities without a fix,
accepted until a date.

## Scope and method

Only throwaway instances with invented data were tested. No agent, test or scan contacted a
provider. The owner alone connected real accounts.

| Part | How |
| --- | --- |
| Threats | [Threat model](../threat-model.md) |
| By hand | hostile Digi pages and Vodafone answers, cookies, redirects, forged and parallel requests, ways to make Digi send codes, races between check, renewal, sign-in and delete, the discovery scripts |
| Code | a review of the whole milestone, and one of the fixes |
| Scans | OWASP ZAP and Schemathesis against the running application; Semgrep, Gitleaks, Grype; the image tests |

### Scans

At the state that was tested by hand, Gitleaks reported two secrets. Both are invented keys in a
test (`0123456789abcdef...` and the same backwards). They are allowed for this one commit, file and
rule. On the code with all fixes, 28 December 2026:

| Check | Result |
| --- | --- |
| Full test run | passed: 4218 tests, 62 skipped |
| `nox -s semgrep` | passed: no finding of high severity, 9 of lower severity about links in templates |
| `nox -s dast` | passed: 44 ZAP rules sent 46736 requests, with no finding that fails the scan and 5 kinds of remark; 1422 invented requests of Schemathesis, 24 operations answered, signed in |
| `nox -s image` | passed: 17 tests of the image in containers |
| `nox -s scan` | passed: 131 packages; no high or critical vulnerability without a written exception, one of them [new](#vulnerabilities-in-the-image) |
| `nox -s secrets` | passed: no secret in the history |

## Findings

### Fixed

| No. | Severity | What |
| --- | --- | --- |
| P1 | Medium | A pattern for due dates took quadratic time. A hostile Digi page of 120 KB stopped all pages for 15 seconds, a larger one for much longer. The pattern is now linear. |
| P2 | Low | Large Digi pages stopped all other pages for 5 to 7 seconds. They are now read beside the web server; the longest stop measured was 0.7 seconds. |
| P5 | Low | A sign-in for a service that was already connected said that nothing was stored, but its tokens were. One for the wrong service replaced a working session. The service is now compared before anything is stored. |
| P6 | Low | The documents promised a limit for pasted Vodafone texts that applies only to counted sign-ins. The documents are corrected. |
| P7 | Low | One cookie with unusual characters made every later Digi check fail. Such cookies are dropped, and at most 50 with 16 KB are kept. |
| P9 | Info | An overlong number in a Digi page reached the handler for unexpected errors. It is refused as unreadable. |
| P11 | Info | Deleted secrets stayed, encrypted, in free parts of the database file. They are now overwritten. Files written before keep theirs until the space is used again. |

### Accepted

| No. | Severity | What and why |
| --- | --- | --- |
| P4 | Low | If Vodafone's list of services cannot be read, the pages do not say that a service may be missing. What was known before is kept. Planned for later. |
| P8 | Low | A restart forgets the minute between two codes, and deleting and adding a Digi account starts all counts again. Both take the owner's own session and the Digi password. |
| N1 | Low | A hostile Vodafone answer with thousands of bills stops all pages for about 7 seconds. |
| N2 | Low | A Vodafone account without bills that was signed in to another service can keep that service from being added again. Signing in with its own service solves it. |
| P3 | Low | An address that Digi's page names without any bill counts as nothing owed. |
| P10 | Info | After a part payment, an older Vodafone bill can show as paid if the amounts happen to match. |
| P12 | Info | Two missing services with the same last four digits give one notice. |
| P13 | Info | A hostile provider can put numbers of its choice into a discovery file. The owner reads it before sharing. |

### Found by the code reviews and fixed

These are faults in what the pages say, not ways in:

- Digi bills were counted twice after Digi wrote an address in another way.
- A new Vodafone bill that has no amount yet made the whole check fail. It is now unknown, never 0.
- With several Vodafone bills of one day, an unpaid one could show as paid.
- "Is not connected" was also said of a service that was connected but not read yet.

### Low findings of earlier milestones

| No. | State at M4 |
| --- | --- |
| M1-4 | **Open, accepted.** Cookies are not separated by port. |
| M1-5 | **In part**, as at [M2](2026-m2-review.md#low-findings-of-m1). |
| M2-L1 | **Open, accepted.** A restart forgets the count of sign-ins. For Digi, each one is an action of the owner. |

## Vulnerabilities in the image

One exception is new, until 28 February 2027: CVE-2026-159452, in the full-text search of SQLite.
Debian 13 has no fix and calls it a minor issue. It needs a crafted search table and a search in
it; the application has no such table and passes no SQL from outside. The others are as at M1; see
[the table of M1](2026-m1-review.md#vulnerabilities-in-the-image).

## What was tried and held

- **Codes.** No forged request, reload, double click, restart, check, renewal or 60 hours of the
  scheduler made the application ask Digi for a code by itself.
- **One sign-in for another account.** A question answered from another browser, for another
  account, too late or after signing out sent nothing.
- **Leaving the provider.** Redirects to other hosts or to HTTP were refused. Cookies for other
  domains were refused, and cookies and tokens went only to the provider's host.
- **Secrets.** Passwords, codes, cookies, tokens and pasted texts were in no log or page, and not
  as plain text in the database, a backup or a restored file.
- **Hostile answers.** Compressed bombs, deep nesting, markup and control characters ended as an
  error of the account or were shown as plain text.
- **Races** between renewal, check, sign-in and delete lost no session and left nothing behind.
- **Amounts.** In 300,000 random Vodafone accounts paid in full, oldest first, no bill was shown
  as less than owed.

## Not tested

The real pages of the providers, certificates that are wrong, names that lead to private
addresses, what real browsers restore in forms, and the attacks by hand on Linux and in Docker.
