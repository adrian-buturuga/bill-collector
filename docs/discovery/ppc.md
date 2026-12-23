# PPC Energie: discovery result

**Decision: go.** Based on one read-only run against one account on 2026-12-23. The account had
one location, 12 listed bills and one unpaid bill.

## What worked

Every request was accepted, with no captcha or bot protection: `GetToken`,
`ConsumptionLocationsAssociatedV2`, `OnlinePaymentsListV2`, `InvoicesListV4` and `PaymentsList`.
`GetToken` returned no refresh token, so the connector signs in again when its token expires.

## Fields

| Need | Field |
|---|---|
| Bill ID | `idInvoiceBill` in `InvoicesListV4` |
| Issue and due date | `date` and `maturity`, both with a time part |
| Amount left to pay | `balance` in `OnlinePaymentsListV2`, with a decimal point |
| Outstanding status | `status`; the only value seen is `Neachitata` |
| Location | `idConsumptionLocation`, `address` |

An outstanding document matches a bill when `documentId` equals `idInvoiceBill`. The document
number does not match.

## Is a bill paid when it is missing from the outstanding list?

Probably. The one unpaid bill was on the list, and the owner recalls one unpaid bill. The other
11 were not on it, and each had a payment of the same amount. Payments carry no bill ID, so that
match is weak evidence.

The connector may use this rule only when the outstanding call succeeded and was read in full.

## Still open

- The total is in `amount` or `currentAmount`; how they differ is not known.
- No partly paid bill, credit or bill in dispute was seen.
- Accounts with several locations, or with gas as well as electricity, were not seen.
