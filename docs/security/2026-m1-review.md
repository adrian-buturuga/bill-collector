# Security review of milestone M1

December 2026. State: branch for M1, with the fix named below.

!!! warning "This was not an independent review"
    The same AI-assisted process that built the application also tested it. It can be blind to its
    own mistakes. A review by somebody else before version 1.0 is recommended.

## Result

No critical or high finding in the application. Two medium findings and one low one, which are
fixed. Low findings and notes are open and listed below. The base image has 23 high or critical
vulnerabilities without a fix, accepted until a date; see [the
image](#vulnerabilities-in-the-image).

## Scope and method

Only throwaway instances with invented data and the invented provider were tested, on `127.0.0.1`
or on Docker networks of their own. No real provider was contacted. The yardstick was OWASP
ASVS level 2, using the items on sign-in, sessions, access control, input, communication, files and
configuration that apply. It was not a complete ASVS assessment.

| Part | How |
| --- | --- |
| Threats | [Threat model](../threat-model.md) |
| Scans of the running application | `nox -s dast`: OWASP ZAP 2.17.1 and Schemathesis 4.36.5, signed in |
| Scans of code, packages and image | Semgrep, Ruff, pip-audit, Gitleaks, Grype 0.124.0 |
| By hand | scripts for HTTP and raw connections, a hostile provider, a hostile TLS server |
| Browsers | Chromium, Firefox and WebKit without a window, behind a Caddy proxy with HTTPS |

### Scans of the running application

`nox -s dast` starts the image twice, with the restrictions of `compose.yaml`, on networks without a
way out. It fails on a finding of high risk, on one of medium risk without a dated exception, on an
error of the application, and when the records do not show answers from behind the sign-in.

A scanner seldom sends what the application accepts. So before each scan every main change is made
once with valid input, and its effect is looked at: add and delete a household and an account, move
an address, mark a bill as paid, sign in with a password and with a code, change the password.

- **ZAP:** 44 rules sent about 35500 requests; 7 more had nothing to try. No finding of high, medium
  or low risk, and 5 kinds of remark that need no action, such as "this is a sign-in form".
- **Schemathesis:** about 1100 invented requests. All 19 private operations answered them, signed
  in. No error of the application. By itself it added and deleted households, deleted an account,
  moved an address and marked a bill. For the others it got only refusals, or an answer that shows
  no effect: add an account, start a check, the four steps of a sign-in at a provider, and change
  the password. All of these were made with valid input before the scan, except two: "check now",
  which is refused for 15 minutes after a check, and "try anyway" after a refusal by the provider.
  The automated tests cover these two.

The scan itself was tested with planted faults:

| Planted | Result |
| --- | --- |
| A session cookie that is not valid | both scans fail: nothing got through, signed in |
| Text of a request put into a page without escaping | ZAP fails: cross-site scripting, high |
| An error of the application for one address | Schemathesis fails |
| A page that says "deleted" and deletes nothing | fails before the scan |
| No content security policy | ZAP fails: two findings of medium risk |
| An image finding without its exception | the scans of every night and of a release fail, that of a pull request lists it |

One alert of ZAP is switched off: rule 40018 (SQL injection) on the sign-in page. It came up in some
runs, for `next` or for `password`, and is a false alarm. ZAP compares answers, and the throttle
changes them after five attempts. By hand, a true and a false condition gave the same answer: in
`password` before and during the lock, in `next` during it. No query gets anything from this form.

ZAP therefore does not guard the sign-in page against SQL injection. Its rules that measure time
still run there, but they are made for other databases, not for SQLite, and the throttle stops most
of their attempts. The dependable guards are Ruff S608 and Bandit B608. Both are part of the default
gate and refuse SQL that is put together from text.

The rule that needs a browser (40026, DOM XSS) is off as well, because it did not finish in
reasonable time.

## Findings

### M1-1 Unfinished requests used up all memory (medium, fixed)

Anybody who could reach the port could open connections and never finish a request. The server
waited for ever, and each connection kept its memory. No sign-in was needed. By default only
programs on the same computer reach the port, hence medium.

- **Evidence:** with a limit of 512 MB, 12000 connections with half a form ended the container
  (`OOMKilled=true`). 1000 idle connections were still open when the test ended.
- **To reproduce:** send `POST /signin` with `Content-Length: 60000` and only half of the body, on
  12000 connections, to your own instance.
- **Fix:** `web/connections.py`. A visitor has 20 seconds to send a request or to take in an answer.
  There are at most 200 connections.
- **Afterwards:** the same test peaks near 92 MB, and the page answers again when it ends.
- **Regression test:** `tests/web/test_connections.py`; 9 of its 10 tests failed before the fix.
- **What remains:** while somebody holds all 200 connections, others get none. This ends with the
  attack.

### M1-2 Strangers could fill the disk through the log (medium, fixed)

The web server wrote a warning for every malformed request, and two for every ordinary request with
the headers `Connection: upgrade` and `Upgrade: x`. This happened before any check of ours, also for
a WebSocket request of a foreign site. No sign-in was needed, and the limit on connections did not
help. A malicious page open in the owner's browser could probably cause it through `localhost` as
well; this was not tried with a browser. The first version of this review rated it as low and named
only malformed requests. That was wrong.

- **Evidence:** one client wrote 169064 lines (19.3 MB) in 40 seconds, which is tens of gigabytes a
  day. Without Docker, nothing limits a log that is kept.
- **To reproduce:** send `GET /healthz` with these two headers again and again on one connection to
  your own instance, and count the lines of the log.
- **Fix:** `logs.py` writes at most 10 messages an hour from the same place in a library. The last
  one says that more are left out, and the first one after that hour says how many. The same holds
  for "request failed", counted for each kind of error, so that one kind does not hide another.
  There are at most 100 such counts; any further kinds share one. `compose.yaml` keeps at most three
  log files of 10 MB.
- **Afterwards:** 230000 upgrade requests, 170000 WebSocket requests and 101000 malformed ones in
  two minutes gave 30 lines. Of 24 other kinds of request without a session, none wrote a line each
  time, apart from a malformed body, which has the same limit. Wrong passwords write a line only
  when they are checked, which the throttle limits.
- **Regression tests:** `tests/test_logs.py`, `tests/web/test_connections.py` and
  `tests/test_compose.py`, seen failing before the fix.

### M1-3 No limit on memory in Docker (low, fixed)

`compose.yaml` now allows 512 MB. With 150 unfinished uploads, 236 sign-ins and constant page loads
in 18 seconds, the application needed at most about 220 MiB.

### Open, low

| No. | Finding | Why it is low, and what would help |
| --- | --- | --- |
| M1-4 | Cookies are not separated by port. Another program on the same host name gets the session cookie. | A property of browsers. Needs a hostile program on the same computer, opened by the owner. A host name of its own helps. |
| M1-5 | Restoring an older backup brings back the old password; the new one is refused. A session that was ended works again if it is younger than 7 days and was used within the last 12 hours. Both were tried. | Needs the old password or a stolen cookie, and a restore by the owner. [What to do after a restore](../backup.md#after-a-restore) is documented. Ending all sessions at a restore is planned for a later milestone. |
| M1-6 | JSON of a provider may contain `NaN` and `Infinity`. | No connector uses it yet. To be decided with the first real connector in M2. |

### Notes

- The database holds each session's CSRF token as plain text. It is useless without the cookie.
- An answer that arrives byte by byte is ended only by the limit for the whole check: 5 minutes, or
  60 seconds for a step of a sign-in.
- Restoring from a backup that somebody changed was only thought through, see the threat model.
- The signed-in administrator can create any number of households.
- `next=/..//other.example` is accepted, but stays on our own site in all three browsers.
- Uvicorn answers malformed HTTP itself, without our security headers. The text is fixed. Accepted.
- Chromium ignores one header (`Cross-Origin-Opener-Policy`) on plain HTTP and says so.
- The image has 11 programs with the SUID or SGID bit. `no-new-privileges` makes them ineffective.
- A browser that never signed in can be locked out during an attack. Accepted; the
  [ways back in](../security.md#sign-in-is-locked) are documented.

## What was tried and held

- **Setup and sign-in.** Of 60 wrong passwords at the same time, 5 were tried and 55 refused. During
  the lock the right password from a new browser was refused, and a known browser got in. Forged
  "known browser" cookies were refused. A forged `X-Forwarded-For` through Caddy did not get around
  the lock.
- **Sessions.** A session set by an attacker is replaced at sign-in. A copied cookie is dead after
  sign-out, and all are after a new password. Cookies are `HttpOnly` and `SameSite=Strict`, and with
  HTTPS also `Secure` with the prefix `__Host-`.
- **Access.** All 19 private operations refuse a request without a session.
- **CSRF.** Missing, empty and foreign tokens gave 403, and so did every foreign `Origin` that was
  tried. Other content types gave 415. A real foreign page in a browser could not read, embed or
  change anything.
- **DNS rebinding.** Foreign, missing, doubled and numeric `Host` values gave 400.
- **Stored script.** A hostile provider put script into every text field: location, bill number,
  status, and the places a code can be sent to. Household names and labels too. Nothing ran.
- **Request forgery.** No setting takes an address. The shared HTTP client refused plain HTTP, other
  ports, internal and metadata addresses, look-alike hosts and `file:`, also after a redirect.
- **Hostile answers.** Endless, compressed bombs, broken encoding, deep JSON, redirect loops, wrong
  certificates: each ended as an error of the account.
- **Secrets.** Passwords, session cookies, provider sessions and the key were in none of: log, error
  pages, database, backup. The log holds the setup token, which is documented.
- **Vault.** A secret moved to another account, one changed bit, and a wrong key were refused.
- **Malformed HTTP.** Broken and contradictory requests, direct and through Caddy, gave 400 or 403.
  No smuggling was seen.
- **Container.** User 10001, no capabilities, read-only except `/data` and `/tmp`, nothing
  executable in `/tmp`. `su`, `mount`, `chroot`, raw sockets and user namespaces were refused.
- **Browsers.** Setup, sign-in with a code, all pages and sign-out worked in all three, without a
  violation of the content security policy.

## Vulnerabilities in the image

Grype lists 23 high or critical vulnerabilities, two of them critical, all in the Debian 13 base
image and all without a fix. Each has an entry in `security-exceptions.yml`, owned by the project
owner. The critical ones expire on 2027-01-31, the others on 2027-02-28. An exception stops counting
as soon as Debian has a fix; the scan then blocks again.

"Loaded" means that the library was in the memory of the running application.

| Part | IDs | Reachable in our container? |
| --- | --- | --- |
| Perl (2 critical, 3 high) | CVE-2026-151128, -151129 (`Module::Load`), -148636 (`CPAN::Meta::YAML`), -82560 (`Pod::Text`), CVE-2026-9538 (`Archive::Tar`) | No. None of these modules is in the image: `perl -M...` fails for each. Grype goes by the package `perl-base`, which comes from the same source. The application starts no other program either. |
| SQLite full-text search | CVE-2026-119373, -119374, -154739, -154740 | Loaded, not used. There is no such table, and no SQL comes from outside. A changed database file could reach it, for example a backup that somebody else could write to. |
| SQLite session extension | CVE-2026-119379 | Loaded, not used. |
| SQLite shell | CVE-2026-119586 | No. The program is not in the image. |
| OpenSSL | CVE-2026-120664 | Loaded and used for provider connections, but only a callback that accepts errors is affected. There is none. |
| C library | CVE-2026-146837, -146838 | Loaded, but only with a hostile `LANG` or a certain locale. The image sets `C.UTF-8`. |
| C++ library | CVE-2026-102010, -95619 | No. Not loaded. |
| ncurses | CVE-2025-69720 | No. Only in the command `infocmp`. |
| libacl | CVE-2026-54369, -54370 | No. Not loaded; needs a privileged program. |
| mount | CVE-2026-76642, -78409, -78410 | No. `fstab` is empty, and there are no privileges. |
| nsenter | CVE-2026-78408 | No. Only when root starts it. |

### Would another base image help?

Measured with the same Grype and database on 2026-12-23. The base images were counted without the
application, and fixes were not looked at. Nothing was switched.

| Image | High or critical IDs | Critical |
| --- | --- | --- |
| Now (Debian 13 slim) | 23 | 2 |
| Now, with Perl, mount, login, ncurses and openssl commands removed | 18 | 0 |
| `python:3.13-alpine` | 4 | 0 |
| Distroless Python on Debian 13 | 32 | 1 |

Removing the packages keeps the base and drops both critical ones from the count. The risk would
hardly change, as the affected Perl modules are not in the image now. The application's modules
still loaded, but it was not tested further. Alpine has the fewest, but uses another C library, for
which every compiled package must exist and be tested again.

## Not tested

- Real providers, their pages and their answers. M1 has none.
- macOS and its Keychain, Linux keyrings, rootless Docker, Podman, SELinux, a real arm64 computer.
- A real phone, a screen reader, and the Romanian text by a native reader.
- The workflows on GitHub, including release and signing. They have never run there.
- Other proxies than Caddy, HTTP/2 to the application, and HTTP/3.
- An attack from many computers, or over days.
- Attacks on the host, the Docker daemon or the kernel, and on side channels.
- Cryptography beyond its use: the libraries were not examined.
- Rules of ZAP that need a browser. ZAP also left out signing out and deleting accounts; these were
  tried by Schemathesis (deleting) and by hand.
- Whether a stolen password hash can be guessed in practice.
