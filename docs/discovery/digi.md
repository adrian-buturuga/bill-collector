# Digi: discovery result

**Decision: go.** Based on one complete read-only run against one account on 2026-12-25.

## What worked

The sign-in with email and password, one code by SMS, the list of bills and the details of single
bills. No captcha was asked for. The sign-in page does load an invisible one, so its presence
alone is not a refusal. There was no other bot protection.

- The answer to "send the code" is not JSON. The answer to "check the code" is JSON with
  `success` and `message`.
- No address had to be chosen: `/auth/address-select` redirected onwards.
- One cookie lives for 90 days.

## Fields

| Need | Where |
|---|---|
| Rows | `div.my-account-tbl-row[data-invoice-address]`, columns `date`, `description`, `amount` |
| Bill ID of a paid bill | By position in the script `client-invoices-cfg` |
| Bill number and date | Title of the details, "Factura … din data de …" |
| Total, left to pay, status | `total`, `remaining` and `status` in the details |
| Amounts | Decimal point and currency |
| Dates | `dd-mm-yyyy` |

The configuration had exactly as many IDs as the page had rows, and the details of the bills that
were compared agreed with their rows in date and amount. The number in the title is not in the row.

## Is a bill paid?

Yes, if it stands under "Facturi achitate". The details of the bills compared said `Achitată`, with
nothing left to pay.

## Still open

- The page had no "Facturi curente" section and no unpaid bill, so the form of an unpaid bill is
  known only from the open-source project named in `THIRD_PARTY_NOTICES.md`.
- A missing section may mean "nothing to pay" only if every ID in the configuration belongs to a
  row under "Facturi achitate". Otherwise a bill was overlooked, and the check fails.
- The form of the due date, codes by email, and accounts with several addresses were not seen.
