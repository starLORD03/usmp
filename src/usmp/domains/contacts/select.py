"""Which contacts items a :class:`~usmp.core.models.Selection` keeps (spec ``contacts.md`` §6).

Contacts have no dates, so only ``collections`` (address books, by name) apply.
"""

from collections import defaultdict
from collections.abc import Iterable

from usmp.core.models import Item, Selection


def select(items: Iterable[Item], selection: Selection) -> set[str]:
    """The ``usmp_id`` of every item ``selection`` keeps.

    Raises ``ValueError`` for a date range, or if the selection names an address book that is
    not there.
    """
    if selection.since is not None or selection.until is not None:
        raise ValueError("contacts have no dates: choose address books by name instead")
    items = list(items)
    books = {i.usmp_id: i for i in items if i.type == "address_book"}
    if not selection.collections:
        return {i.usmp_id for i in items}
    by_name: dict[str, list[str]] = defaultdict(list)
    for book in books.values():
        by_name[str(book.payload.get("name", "")).casefold()].append(book.usmp_id)
    unknown = [n for n in selection.collections if n.casefold() not in by_name]
    if unknown:
        available = ", ".join(sorted(str(b.payload.get("name")) for b in books.values()))
        raise ValueError(f"no address book named {unknown[0]!r}; available: {available or 'none'}")
    named = {bid for n in selection.collections for bid in by_name[n.casefold()]}
    return named | {
        i.usmp_id
        for i in items
        if i.type != "address_book" and (i.type != "contact" or i.parent in named)
    }
