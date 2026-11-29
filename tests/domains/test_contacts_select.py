from datetime import UTC, datetime

import pytest

from usmp import domains
from usmp.core.models import Item, Selection
from usmp.domains.contacts import address_book_item, contact_item


def data() -> list[Item]:
    friends = address_book_item("x", "f", {"name": "Friends"})
    work = address_book_item("x", "w", {"name": "Work"})
    return [
        friends,
        work,
        contact_item("x", "1", {"uid": "1", "full_name": "A"}, parent=friends.usmp_id),
        contact_item("x", "2", {"uid": "2", "full_name": "B"}, parent=work.usmp_id),
    ]


def test_address_books_by_name_ignoring_case() -> None:
    items = data()
    kept = domains.select("contacts", items, Selection(collections=["friends"]))
    assert kept == {items[0].usmp_id, items[2].usmp_id}


def test_no_names_keeps_everything() -> None:
    items = data()
    assert domains.select("contacts", items, Selection()) == {i.usmp_id for i in items}


def test_unknown_address_book_lists_the_ones_there() -> None:
    with pytest.raises(
        ValueError, match="no address book named 'Family'; available: Friends, Work"
    ):
        domains.select("contacts", data(), Selection(collections=["Family"]))


def test_dates_do_not_apply() -> None:
    since = datetime(2026, 1, 1, tzinfo=UTC)
    with pytest.raises(ValueError, match="contacts have no dates"):
        domains.select("contacts", data(), Selection(since=since))
