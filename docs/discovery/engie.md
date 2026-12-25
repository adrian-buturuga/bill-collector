# Engie Romania: discovery result

**Decision: go.** Based on one read-only run against one account on 2026-12-23.

## What worked

Login with username and password worked without a captcha. Places of consumption, divisions,
`invoices/history-only`, both balance requests and contracts were all accepted.

**Token refresh was refused with 403.** The connector therefore signs in again when its token
has expired, about once per daily check. It must not try the refresh on every check.

## Fields

| Need | Field |
|---|---|
| Bill ID | `invoice_number` |
| Issue and due date | `invoiced_at` and `due_date`, as `yyyy-mm-dd` |
| Total | `total`, text with a decimal point |
| Amount left to pay | `unpaid`, a whole number or text with a decimal point |
| Overdue | `is_overdue`, only in the balance details |
| Contract account | `contract_account_number` |

There is no status field. A bill is paid when `unpaid` is 0; a bill that is still open has a
positive amount.

## Balance

The balance widget and the balance details agreed with each other, and both equalled the sum of
the unpaid bills. The balance must not be added to the bills; it serves as a cross-check.

## Still open

- Electricity was not seen, so it is not known whether it shares a balance with gas.
- Accounts with several locations were not seen.
- Why the refresh was refused, for example a changed client ID. This does not block the connector.
- No partly paid bill or credit was seen. The details also have a `pending` list, empty here.
