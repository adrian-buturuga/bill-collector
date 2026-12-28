"""Why the latest check or renewal of an account stopped, in words.

The words are made when they are shown, from what the other account is called then.
"""

from bill_collector.storage.repo import Records, Stopped
from bill_collector.web.present import CATEGORIES
from bill_collector.web.rendering import clean
from bill_collector.web.signin import DETAILS
from bill_collector.web.translations import Translator


def _detail(t: Translator, records: Records, account_id: str, note: Stopped) -> str | None:
    key = DETAILS.get(note.detail)
    if key is None:
        return None
    holder = next((clean(a.label) for a in records.accounts if a.id == note.holder), None)
    if note.detail == "service_taken":
        if holder is None:
            return t("detail.service_taken_gone")
        return t(key, account=holder)
    if note.detail == "service_changed":
        own = [x.provider_location_id for x in records.locations if x.account_id == account_id]
        if not own:
            return None
        if holder is None:
            return t(key, number=own[0][-4:])
        return t("detail.service_changed_taken", number=own[0][-4:], account=holder)
    return t(key)


def why_stopped(t: Translator, records: Records, account_id: str) -> str | None:
    """The category and what there is to add to it; ``None`` if nothing is kept or known."""
    note = records.stopped.get(account_id)
    if note is None:
        return None
    category = next((text for name, text in CATEGORIES.items() if name == note.category), None)
    detail = _detail(t, records, account_id, note)
    if category is None or detail is None:
        return None
    return f"{t(category)} {detail}"
