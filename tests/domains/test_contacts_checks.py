from usmp import domains
from usmp.domains.contacts import address_book_item, contact_item
from usmp.domains.contacts.checks import LARGE_PHOTO


def test_odd_contacts_are_found_with_a_hint_but_no_content() -> None:
    book = address_book_item("x", "b", {"name": "Friends"})
    empty = contact_item("x", "1", {"uid": "u1", "notes": ["secret note"]}, parent=book.usmp_id)
    group = contact_item("x", "2", {"uid": "g1", "kind": "group"}, parent=book.usmp_id)
    photo = "data:image/png;base64," + "A" * LARGE_PHOTO
    big = contact_item("x", "3", {"uid": "u3", "full_name": "Zoë", "photo": photo},
                       parent=book.usmp_id)  # fmt: skip
    first = contact_item("x", "4", {"uid": "dup", "full_name": "Sam"}, parent=book.usmp_id)
    second = contact_item("x", "5", {"uid": "dup", "emails": [{"address": "s@example.com"}]},
                          parent=book.usmp_id)  # fmt: skip

    found = domains.warnings("contacts", [book, empty, group, big, first, second])

    assert [(w.usmp_id, w.field) for w in found] == [
        (empty.usmp_id, "full_name"),
        (big.usmp_id, "photo"),
        (second.usmp_id, "uid"),
    ]
    assert found[0].hint == "UID u1"
    assert "1 other card" in found[2].detail
    text = " ".join(f"{w.detail} {w.hint}" for w in found)
    for private in ("secret", "Zoë", "Sam", "s@example.com"):
        assert private not in text


def test_long_uids_are_shortened_in_the_hint() -> None:
    card = contact_item("x", "1", {"uid": "u" * 100})
    (warning,) = domains.warnings("contacts", [card])
    assert warning.hint == "UID " + "u" * 60 + "…"
