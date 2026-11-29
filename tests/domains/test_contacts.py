from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from usmp import domains
from usmp.core.models import Item
from usmp.domains.contacts import address_book_item, canonicalize, contact_item, problems

BASE: dict[str, Any] = {"uid": "c-1@example.com"}


def contact(**fields: Any) -> dict[str, Any]:
    return canonicalize("contact", {**BASE, **fields})


class TestCanonicalForm:
    def test_minimal_contact_is_unchanged(self) -> None:
        assert contact() == BASE

    def test_defaults_blanks_and_empty_parts_are_dropped(self) -> None:
        assert (
            contact(
                kind="individual",
                full_name="  ",
                name={"given": " ", "family": None},
                organizations=[{"name": "", "units": [" "]}],
                addresses=[{"street": "  "}],
                notes=["", "  "],
                emails=[],
            )
            == BASE
        )

    def test_types_are_lower_case_sorted_and_unique(self) -> None:
        c = contact(phones=[{"number": "+1 555 0100", "types": ["VOICE", "cell", "Cell"]}])
        assert c["phones"] == [{"number": "+1 555 0100", "types": ["cell", "voice"]}]

    def test_categories_are_sorted_but_emails_keep_their_order(self) -> None:
        c = contact(
            categories=["Work", "Family", "Work"],
            emails=[{"address": "b@example.com"}, {"address": "a@example.com"}],
        )
        assert c["categories"] == ["Family", "Work"]
        assert [e["address"] for e in c["emails"]] == ["b@example.com", "a@example.com"]

    def test_text_is_trimmed_but_inner_lines_kept(self) -> None:
        c = contact(notes=["  one\ntwo  "], addresses=[{"street": "1 Main St\nApt 2 "}])
        assert c["notes"] == ["one\ntwo"]
        assert c["addresses"] == [{"street": "1 Main St\nApt 2"}]

    def test_provider_data_drops_empty_entries(self) -> None:
        c = contact(provider_data={"google": {}, "vcard": {"properties": ["GENDER:F"]}})
        assert c["provider_data"] == {"vcard": {"properties": ["GENDER:F"]}}

    @pytest.mark.parametrize("value", ["2026-02-28", "--02-29", "1990-12-31"])
    def test_partial_dates(self, value: str) -> None:
        assert contact(birthday=value)["birthday"] == value

    @pytest.mark.parametrize("value", ["2026-02-30", "--13-01", "20260101", "yesterday"])
    def test_bad_dates_are_rejected(self, value: str) -> None:
        with pytest.raises(ValidationError):
            contact(birthday=value)

    def test_only_groups_have_members(self) -> None:
        group = contact(kind="group", members=["urn:uuid:a"])
        assert group["members"] == ["urn:uuid:a"]
        with pytest.raises(ValidationError, match="only a group"):
            contact(members=["urn:uuid:a"])

    @pytest.mark.parametrize(
        "fields",
        [
            {"uid": " "},
            {"emails": [{"address": ""}]},
            {"phones": [{"number": "1", "pref": 0}]},
            {"urls": [{"uri": "x", "types": ["has space"]}]},
            {"kind": "robot"},
            {"provider_data": {"Bad Name": {"a": 1}}},
            {"nickname": "typo"},
        ],
    )
    def test_invalid_payloads_are_rejected(self, fields: dict[str, Any]) -> None:
        with pytest.raises(ValidationError):
            contact(**fields)

    @given(
        st.lists(st.sampled_from(["home", "WORK", "cell", "Fax", "x-custom"]), max_size=6),
        st.lists(st.text(min_size=0, max_size=8), max_size=5),
    )
    def test_canonical_form_is_stable(self, types: list[str], categories: list[str]) -> None:
        once = contact(phones=[{"number": "1", "types": types}], categories=categories)
        assert canonicalize("contact", once) == once


class TestProblems:
    def test_valid_and_canonical(self) -> None:
        assert problems("contact", contact(full_name="Sam")) == []
        assert problems("address_book", {"name": "Friends"}) == []

    def test_not_canonical(self) -> None:
        found = problems("contact", {**BASE, "full_name": " Sam "})
        assert found == ["not in canonical form (fields: full_name); use canonicalize()"]

    def test_invalid(self) -> None:
        assert problems("address_book", {"name": ""})[0].startswith("name:")

    def test_unknown_type(self) -> None:
        assert "unknown contacts item type 'note'" in problems("note", {})[0]


def test_item_builders_set_domain_and_parent() -> None:
    book = address_book_item("x", "b", {"name": "Friends", "description": " "})
    card = contact_item("x", "c", {**BASE, "full_name": "Sam"}, parent=book.usmp_id)

    assert (book.domain, book.type, book.payload) == (
        "contacts",
        "address_book",
        {"name": "Friends"},
    )
    assert (card.domain, card.parent, card.schema_version) == ("contacts", book.usmp_id, 1)
    assert domains.validate(card) == []


def test_registered_with_the_engine() -> None:
    known = domains.get("contacts", 1)
    assert known is not None
    assert set(known.types) == {"address_book", "contact"}
    bad = Item.create(
        connector="x", native_id="1", domain="contacts", type="contact", schema_version=1,
        payload={"uid": ""},
    )  # fmt: skip
    assert domains.validate(bad)
