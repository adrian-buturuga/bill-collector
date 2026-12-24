"""Learn how PPC Energie's answers look, without keeping any data from them.

The request format is adapted from HAForgeLabs/utilitati_romania (MIT); see
THIRD_PARTY_NOTICES.md.
"""

import base64
import html
import sys
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from uuid import uuid4

from common import MAX_LOCATIONS, Outcome, Provider, Recorder, StoppedError, UnreadableError
from common import amount, leaves, run, text_of
from defusedxml import DefusedXmlException
from defusedxml.ElementTree import ParseError, fromstring
from shape import STATUS_FIELDS, shape

URL = "https://myppc.ppcenergy.ro/me/rfc"
LOGIN = "GetToken"
LOCATIONS = "ConsumptionLocationsAssociatedV2"
OUTSTANDING = "OnlinePaymentsListV2"
BILLS = "InvoicesListV4"
PAYMENTS = "PaymentsList"

_APPLICATION = "19782da0-4f66-4c28-b40e-60d8ab39f243"  # the app's own public identifier
_NIL = "{http://www.w3.org/2001/XMLSchema-instance}nil"

type Row = dict[str, Any]


@dataclass(frozen=True, slots=True)
class Facts:
    """Counts and yes/no answers; ``None`` means it could not be determined."""

    complete: bool
    locations: int
    locations_checked: int
    bills: int
    bills_per_location: list[int | None]
    outstanding_documents: int | None = None
    outstanding_matching_a_bill_by_id: int | None = None
    outstanding_matching_a_bill_by_number: int | None = None
    status_texts: list[str] | None = None
    all_matched_balances_equal_totals: bool | None = None
    matched_balances_equal: int | None = None
    matched_balances_different: int | None = None
    matched_balances_unclear: int | None = None
    payments_matched_by: str | None = None
    listed_bills_with_payment: int | None = None
    listed_bills_without_payment: int | None = None
    unlisted_bills_with_payment: int | None = None
    unlisted_bills_without_payment: int | None = None
    listed_bills_with_zero_balance: int | None = None


def _name(element: Any) -> str:
    return str(element.tag).rpartition("}")[2]


def _to_data(element: Any) -> Any:
    children = list(element)
    if not children:
        if element.get(_NIL, "").strip().lower() == "true":
            return None
        return (element.text or "").strip()
    result: dict[str, Any] = {}
    for child in children:
        name, value = _name(child), _to_data(child)
        if name not in result:
            result[name] = value
        elif isinstance(result[name], list):
            result[name].append(value)
        else:
            result[name] = [result[name], value]
    return result


def read_soap(body: bytes) -> tuple[Any, bool]:
    """The content of a SOAP answer, and whether it is a fault."""
    try:
        root = fromstring(body)
        content = next(node for node in root if _name(node) == "Body")
        answer = next(iter(content))
        return _to_data(answer), _name(answer) == "Fault"
    except (
        ParseError,
        DefusedXmlException,
        StopIteration,
        ValueError,
        LookupError,
        RecursionError,
    ):
        raise UnreadableError from None


def _envelope(operation: str, data: dict[str, str], token: str) -> bytes:
    login = f"<urn:userAuthentication>{html.escape(token)}</urn:userAuthentication>"
    values = "".join(f"<{key}>{html.escape(value)}</{key}>" for key, value in data.items())
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<SOAP-ENV:Envelope xmlns:SOAP-ENV="http://schemas.xmlsoap.org/soap/envelope/"'
        ' xmlns:urn="urn:cros:document:types:myenel"><SOAP-ENV:Header>'
        f"<urn:applicationUuid>{_APPLICATION}</urn:applicationUuid>{login if token else ''}"
        "</SOAP-ENV:Header><SOAP-ENV:Body>"
        f"<urn:{operation}Request>{values}</urn:{operation}Request>"
        "</SOAP-ENV:Body></SOAP-ENV:Envelope>"
    ).encode()


def answer_rows(answer: Any) -> list[Row]:
    """The rows of a whole answer. Without ``Rows`` there are none, only messages or codes."""
    return rows(answer["Rows"]) if isinstance(answer, dict) and answer.get("Rows") else []


def rows(value: Any) -> list[Row]:
    """The objects of a list, however the answer wraps them."""
    while isinstance(value, dict) and ("Rows" in value or "Row" in value):
        value = value.get("Rows", value.get("Row"))
    items = value if isinstance(value, list) else [value]
    return [item for item in items if isinstance(item, dict)]


@dataclass(slots=True)
class _Service:
    recorder: Recorder
    session: str
    token: str = ""
    customer: str = ""

    async def call(self, operation: str, **data: str) -> Any:
        headers = {
            "Accept": "text/xml",
            "Content-Type": "text/xml; charset=UTF-8",
            "SOAPAction": f'"{operation}"',
            "SOURCE_CHANNEL": "PPC_APP_ROM",
            "TOUCHPOINT": "app",
            "SID": self.session,
            "TID": str(uuid4()),
            "CLIENT_IP": "127.0.0.1",
            "User-Agent": "Apache-HttpClient/4.5.5 (Java/21.0.0)",
        }
        if self.customer:
            headers["ENEL_ID"] = self.customer
        return await self.recorder.call(
            operation,
            "POST",
            URL,
            reader=read_soap,
            login=operation == LOGIN,
            headers=headers,
            content=_envelope(operation, data, self.token),
        )

    async def sign_in(self) -> None:
        pair = f"{self.recorder.email}:{self.recorder.password}".encode()
        encoded = base64.b64encode(pair).decode()
        self.recorder.secrets.add(encoded)
        found = answer_rows(await self.call(LOGIN, userAuthentication=encoded))
        token = text_of(found[0].get("access_token")) if found else ""
        customer = text_of(found[0].get("enelid")) if found else ""
        if not token or not customer:
            raise StoppedError(Outcome.LOGIN_REFUSED)
        self.recorder.secrets.add(token)
        self.token, self.customer = token, customer


def _location_ids(answer: Any) -> list[str]:
    found: dict[str, None] = {}
    for group in answer_rows(answer):
        for location in rows(group.get("consumptionLocations")):
            keys = ("idConsumptionLocation", "noConsumptionLocation", "pod")
            number = next(filter(None, (text_of(location.get(key)) for key in keys)), "")
            if number:
                found[number] = None
    return list(found)


def _total(bill: Row) -> Decimal | None:
    return amount(bill.get("amount") or bill.get("currentAmount"))


def _bill_id(bill: Row) -> str:
    return text_of(bill.get("idInvoiceBill"))


def _status_texts(documents: list[Row]) -> list[str]:
    return sorted(
        {
            str(shape({key: value}, keep=STATUS_FIELDS)[key])
            for document in documents
            for key, value in document.items()
            if key in STATUS_FIELDS and not isinstance(value, dict | list)
        }
    )


def _outstanding_facts(documents: list[Row], bills: list[Row]) -> dict[str, Any]:
    by_id = {_bill_id(bill): bill for bill in bills if _bill_id(bill)}
    numbers = {text_of(bill.get("bill")) for bill in bills} - {""}
    ids = [text_of(document.get("documentId")) for document in documents]
    equal = different = unclear = 0
    for document, number in zip(documents, ids, strict=True):
        if number not in by_id:
            continue
        balance, total = amount(document.get("balance")), _total(by_id[number])
        if balance is None or total is None:
            unclear += 1
        elif balance == total:
            equal += 1
        else:
            different += 1
    settled = different == 0 if equal + different and (different or not unclear) else None
    return {
        "outstanding_documents": len(documents),
        "outstanding_matching_a_bill_by_id": sum(number in by_id for number in ids),
        "outstanding_matching_a_bill_by_number": sum(number in numbers for number in ids),
        "status_texts": _status_texts(documents),
        "all_matched_balances_equal_totals": settled,
        "matched_balances_equal": equal,
        "matched_balances_different": different,
        "matched_balances_unclear": unclear,
    }


def _paid(bills: list[Row], payments: list[Row]) -> tuple[str, list[bool]]:
    """Whether each bill has a payment: by reference if payments have one, else by amount."""
    references = {text_of(value) for _, value in leaves(payments)} - {""}
    paid = [bool({_bill_id(b), text_of(b.get("bill"))} & references) for b in bills]
    if any(paid):
        return "reference", paid
    # A payment is used only once, since bills can have equal amounts.
    totals = Counter(amount(payment.get("total")) for payment in payments)
    del totals[None]
    paid = []
    for bill in bills:
        total = _total(bill)
        paid.append(totals[total] > 0)
        totals[total] -= 1
    return "amount", paid


def _payment_facts(
    documents: list[Row], bills: list[Row], payments: list[Row] | None
) -> dict[str, Any]:
    balances = {text_of(d.get("documentId")): amount(d.get("balance")) for d in documents}
    listed = {number: balance for number, balance in balances.items() if number}
    keys = [{_bill_id(bill), text_of(bill.get("bill"))} & listed.keys() for bill in bills]
    facts: dict[str, Any] = {
        "listed_bills_with_zero_balance": sum(any(listed[n] == 0 for n in k) for k in keys)
    }
    if payments is None:
        return facts
    method, paid = _paid(bills, payments)
    counts = Counter((bool(key), has) for key, has in zip(keys, paid, strict=True))
    return facts | {
        "payments_matched_by": method,
        "listed_bills_with_payment": counts[True, True],
        "listed_bills_without_payment": counts[True, False],
        "unlisted_bills_with_payment": counts[False, True],
        "unlisted_bills_without_payment": counts[False, False],
    }


@dataclass(slots=True)
class _Found:
    locations: list[str] = field(default_factory=list)
    outstanding: Any = None
    bills: list[Row] = field(default_factory=list)
    counts: list[int | None] = field(default_factory=list)
    payments: list[Row] = field(default_factory=list)
    all_payments: bool = False


async def _read(service: _Service, found: _Found) -> None:
    found.locations = _location_ids(await service.call(LOCATIONS))
    found.outstanding = await service.call(OUTSTANDING)
    worked = True
    for number in found.locations[:MAX_LOCATIONS]:
        answer = await service.call(BILLS, idConsumptionLocation=number)
        found.counts.append(None if answer is None else len(answer_rows(answer)))
        found.bills += answer_rows(answer)
        answer = await service.call(PAYMENTS, idConsumptionLocation=number)
        worked = worked and answer is not None
        found.payments += answer_rows(answer)
    found.all_payments = worked


async def collect(recorder: Recorder) -> Facts:
    """Sign in once and read the lists of bills, outstanding documents and payments."""
    service = _Service(recorder, str(uuid4()))
    await service.sign_in()
    found = _Found()
    try:
        await _read(service, found)
    except StoppedError as stopped:
        if not found.locations:
            raise
        recorder.ended = stopped.outcome
    known: dict[str, Any] = {}
    if found.outstanding is not None:
        clients = answer_rows(found.outstanding)
        documents = [row for client in clients for row in rows(client.get("documentList"))]
        known |= _outstanding_facts(documents, found.bills)
        payments = found.payments if found.all_payments else None
        known |= _payment_facts(documents, found.bills, payments)
    return Facts(
        complete=recorder.complete,
        locations=len(found.locations),
        locations_checked=len(found.counts),
        bills=len(found.bills),
        bills_per_location=found.counts,
        **known,
    )


PROVIDER = Provider(
    id="ppc",
    name="PPC Energie",
    hosts=frozenset({"myppc.ppcenergy.ro"}),
    operations=(LOGIN, LOCATIONS, OUTSTANDING, BILLS, PAYMENTS),
    facts=(Facts,),
    collect=collect,
    words=("reference", "amount"),
)

if __name__ == "__main__":
    sys.exit(run(PROVIDER))
