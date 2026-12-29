# Vodafone: discovery result

**Decision: go.** Based on read-only runs against one login with two services, on 2026-12-25 and
2026-12-28.

## What worked

The two tokens which the browser holds after a sign-in were accepted and renewed, and every
request succeeded. There was no captcha or other bot protection.

- Each renewal gives a new pair. The tokens carry no readable lifetime.
- Both sessions still worked after pauses of 1, 2, 4 and 8 hours. Longer pauses are not confirmed.

## One service for each sign-in

Vodafone remembers for each session which service is selected on the website. The tokens stay the
same when another one is selected, and `customerBill` answers for the selected service whatever
`banId` is asked for. So asking for several accounts returns the same bills several times.

Two separate sign-ins, each with its own service selected, worked side by side: different billing
accounts, no bill in common, and each kept its service when renewed. The app therefore needs one
sign-in for each service and never selects a service itself.

## Fields

| Need | Where |
|---|---|
| Selected billing account | `vfOdsBan` in `userinfo` |
| All billing accounts of the login | `ban.crmBanFaId` of the `contact-roles` entries with `entityClass` `BAN`; their `entityId` is another number |
| Bills | `customerBill`: `id`, `billNo`, `billDate`, `paymentDueDate`, `amountDue` |
| What is owed | `financialAccount.accountBalance`, a list with one `amount` |
| Currency | `unit`, written `lei` |

## Is a bill paid?

**`leftToPay` and `paymentStatus` do not say.** `leftToPay` is the smaller of the total and the
balance of the whole account, on every bill, so bills paid long ago look unpaid as long as
anything is owed.

**A bill just issued may be listed without an amount:** `amountDue`, `leftToPay` and
`paymentStatus` are all null, while the rest of the row is as usual. The app keeps it as a bill of
unknown amount. A balance that is not a sum of the newest older bills usually includes it, but
not certainly: a part payment, a credit or bills paid out of order give such a balance too.
Such a bill is never taken as paid. The app can still get a bill wrong if bills were paid out of
order, or if there was a credit or part payment and the balance does not have the newest bill yet.

The balance does say what is owed. For both services it equalled the newest bill, which was the
only unpaid one. The app counts the balance from the newest bill back.

## Still open

- An account without debt, with a credit, or without any bill was not seen.
- The balance might lag behind a bill that has just been issued.
