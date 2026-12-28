# Security

## What is protected

- Saved provider passwords, cookies and tokens are encrypted (AES-256-GCM). See
  [what is stored](#what-is-stored-for-each-provider).
- The key is never in the data folder. It is in the system keychain or in a separate file.
- The page has one administrator, with a password and a setup token at the first start.
- Out of the box, only this computer can reach the page.

## What is stored for each provider

| Provider | Stored encrypted | Never stored |
| --- | --- | --- |
| PPC, Engie | email address, password and the provider's token | |
| Digi | email address and the cookies of the sign-in | the password, the code |
| Vodafone | two tokens and the number of the billing account | the password, which is never asked for, and the copied text as pasted |

**The Vodafone tokens give access to your whole Vodafone account**, all its services, not only to
the bills of one. Somebody who has the database and the key has that access too.

## What is not protected

- **Someone who controls the running computer can get the key.**
- **Bills and addresses are not encrypted by the program.** Neither are its notes about which
  Vodafone billing account an account reads and which others the login has: they hold billing
  account numbers. Use disk encryption, and keep your backups private.
- **Key files on Windows get no access check.** Anybody who can read the folder can read the key.
  Keep it in your own user folder. For the Docker `secrets` folder, use the `icacls` command in
  [Docker](docker.md#2-create-the-encryption-key). On Linux the program refuses a key file that
  other users can read.
- After a key leak, **rotate the key and change your passwords at the providers**. Old backups
  still open with the old key.
- **For Digi and Vodafone, a leak of the key and the database gives away the signed-in session
  itself**, which works without the password. Where the provider offers it, end the open sessions
  there. Change the password, and sign in again in Bill Collector. It is not confirmed whether a
  password change ends a session.
- The setup token stays in `docker compose logs` until the container is removed. It is useless
  after you have chosen a password.

## Other devices

By default the program listens on `127.0.0.1`. Do not open it to your network without HTTPS:
other devices could read your password.

For access from elsewhere, put an HTTPS reverse proxy in front of it and set:

| Name | Value |
| --- | --- |
| `BILL_COLLECTOR_PUBLIC_URL` | the address you type in the browser, such as `https://bills.example.com` |
| `BILL_COLLECTOR_ALLOWED_HOSTS` | `["localhost", "127.0.0.1", "bills.example.com"]` |
| `BILL_COLLECTOR_TRUSTED_PROXIES` | the address of the proxy, such as `["192.168.1.2"]` |

## Sign-in is locked

After 5 wrong passwords, sign-in waits longer each time, up to 15 minutes. Browsers that signed
in before are counted apart, so another device cannot keep you out. Ways back in:

1. Use a browser that has signed in before.
2. Stop the program, run `bill-collector reset-admin`, and **start it again**. It prints a new
   setup token. See [Docker](docker.md#everyday-commands) for the Docker commands.
3. Make it listen on `127.0.0.1` only (the default), so that others cannot try passwords.

Without Docker, commands are written `uv run --locked --no-dev bill-collector reset-admin`.

## Surprises that are intended

- **A link from another site shows the sign-in page**, although you are signed in. Your browser
  does not send the cookie with such a link. Type the address, or reload the page.
- **Some programs cannot connect to `localhost`** in Docker. They try only the IPv6 address, and
  the page is published on IPv4 only. Use `127.0.0.1` instead.

## Not tested

Nobody has tried these yet: macOS and its Keychain, a Linux keyring, rootless Docker, Podman and
SELinux. The image for arm64 was only started in an emulator, not on a real arm64 computer. The
Windows Credential Manager was tried by hand; the automated tests use a stand-in for it.

## Reviews

Each milestone ends with a security review. See the [threat model](threat-model.md) and the
reviews of [M1](security/2026-m1-review.md), [M2](security/2026-m2-review.md) and
[M4](security/2026-m4-review.md).

## Report a problem

See `SECURITY.md` in the project. Do not put a security problem in a public issue.
