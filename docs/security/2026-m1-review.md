# Security review of milestone M1

December 2026. State: branch for M1, with the fix named below.

!!! warning "This was not an independent review"
    The same AI-assisted process that built the application also tested it. It can be blind to its
    own mistakes. A review by somebody else before version 1.0 is recommended.

## Result

No critical or high finding in the application. One medium finding, which is fixed. Low findings and
notes are open and listed below. The base image has 23 high or critical vulnerabilities without a
fix, accepted until a date; see [the image](#vulnerabilities-in-the-image).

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
way out. It fails on a finding of high risk, on an error of the application, and when the records do
not show answers from behind the sign-in.

- **ZAP:** 51 rules sent about 35700 requests. No finding of high, medium or low risk, and 5 kinds of
  remark that need no action, such as "this is a sign-in form".
- **Schemathesis:** about 1150 invented requests to all 19 private operations. No error of the application.

The scan itself was tested with planted faults:

| Planted | Result |
| --- | --- |
| A session cookie that is not valid | both scans fail: nothing got through, signed in |
| Text of a request put into a page without escaping | ZAP fails: cross-site scripting, high |
| An error of the application for one address | Schemathesis fails |

One alert of ZAP is switched off: rule 40018 (SQL injection) for the parameter `next` of the sign-in
page. It is a false alarm. ZAP compares answers, and the throttle changes them after five attempts.
By hand, a true and a false condition gave the same answer, and no query gets this value. The rules
of ZAP that measure time still try it. The rule that needs a browser (40026, DOM XSS) is off as well,
because it did not finish in reasonable time.

## Findings

### M1-1 Unfinished requests used up all memory (medium, fixed)

Anybody who could reach the port could open connections and never finish a request. The server
waited for ever, and each connection kept its memory. No sign-in was needed. By default only programs
on the same computer reach the port, hence medium.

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

### Open, low

| No. | Finding | Why it is low, and what would help |
| --- | --- | --- |
| M1-2 | Requests that are not HTTP write a log line each, without a limit. `compose.yaml` sets no log rotation, so the disk could fill up. | Needs access to the port. Log rotation in `compose.yaml` would help. |
| M1-3 | `compose.yaml` sets no memory limit. | M1-1 is fixed; a limit would contain the next one. |
| M1-4 | Cookies are not separated by port. Another program on the same host name gets the session cookie. | A property of browsers. Needs a hostile program on the same computer, opened by the owner. A host name of its own helps. |
| M1-5 | Backups contain the hashes of sessions. Restoring one could make a session valid again that was ended, if it is younger than 7 days. Found by reading, not tried. | Needs the stolen cookie as well. Ending all sessions at a restore would help. |
| M1-6 | JSON of a provider may contain `NaN` and `Infinity`. | No connector uses it yet. To be decided with the first real connector in M2. |

### Notes

- The database holds each session's CSRF token as plain text. It is useless without the cookie.
- An answer that arrives byte by byte is ended only by the limit for the whole check: 5 minutes, or
  60 seconds for a step of a sign-in.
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
  tried. Other content types gave 415. A real foreign page in a browser could not read, embed or change anything.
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
- **Container.** User 10001, no capabilities, read-only except `/data` and `/tmp`, nothing executable
  in `/tmp`. `su`, `mount`, `chroot`, raw sockets and user namespaces were refused.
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
| Perl (2 critical, 3 high) | CVE-2026-151128, -151129, -148636, -82560, CVE-2026-9538 | No. Perl is there, but the application starts no other program. |
| SQLite full-text search | CVE-2026-119373, -119374, -154739, -154740 | Loaded, not used. There is no such table, and no SQL comes from outside. A changed database file could; whoever can change it already has the data. |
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

Removing the packages keeps the base and drops both critical ones. The application's modules still
loaded, but it was not tested further. Alpine has the fewest, but uses another C library, for which
every compiled package must exist and be tested again.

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
