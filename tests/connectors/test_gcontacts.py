"""The Google Contacts connector against an in-memory People API."""

import base64
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from tests.connectors.fake_google import NO_WAIT
from tests.connectors.fake_people import FakePeople
from usmp.cli.app import app
from usmp.connectors import gcal, gcontacts
from usmp.connectors._ical import NOT_MARKED
from usmp.connectors.gcontacts import BOOK_ID, TOO_LARGE, GoogleContactsConnector
from usmp.connectors.memory import MemoryConnector
from usmp.connectors.vcard import VcardConnector
from usmp.core.engine import MigrationResult, migrate, resume
from usmp.core.models import Item, ItemStatus, UndoOutcome
from usmp.core.progress import read_progress
from usmp.core.undo import undo
from usmp.domains.contacts import address_book_item, contact_item
from usmp.sdk.connector import ConnectorError, Removal, RemovalOutcome
from usmp.testing import ConnectorConformance
from usmp.testing.synthetic_contacts import PHOTO, contacts_items


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gcal._Api, "policy", NO_WAIT)


@pytest.fixture
def people(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakePeople]:
    fake = FakePeople()
    monkeypatch.setattr(
        GoogleContactsConnector, "session_for", staticmethod(lambda account, write: fake.session)
    )
    with fake:
        yield fake


def connector() -> GoogleContactsConnector:
    return GoogleContactsConnector({"account": "me@example.com"})


def sample() -> list[Item]:
    book = address_book_item("seed", "b", {"name": "Work", "description": "Colleagues"})
    zoe = {
        "uid": "zoe@x",
        "full_name": "Dr. Zoë García",
        "name": {"prefixes": "Dr.", "given": "Zoë", "additional": "Ann", "family": "García"},
        "nicknames": ["Zo"],
        "organizations": [{"name": "Acme, Inc.", "units": ["R&D", "Lab 2"]}],
        "titles": ["Engineer"],
        "roles": ["Lead"],
        "emails": [
            {"address": "zoe@example.com", "types": ["home"], "pref": 1},
            {"address": "zoe@work.example.com", "types": ["internet", "work"]},
            {"address": "z@other.example.com", "label": "Gym buddy"},
        ],
        "phones": [
            {"number": "+1 555 0100", "types": ["cell", "voice"]},
            {"number": "+1 555 0101", "types": ["fax", "home"]},
        ],
        "addresses": [
            {
                "street": "1 Main St\nApt 2",
                "locality": "Springfield",
                "region": "IL",
                "postal_code": "62701",
                "country": "USA",
                "types": ["home"],
            },
        ],
        "urls": [{"uri": "https://example.com/zoe?a=1,b=2", "pref": 1}],
        "online_services": [{"uri": "xmpp:zoe@chat.example.com", "service": "Jabber"}],
        "birthday": "--03-15",
        "anniversary": "2012-06-01",
        "notes": ["Line 1\nLine 2; semi, comma \\ back", "A second note"],
        "categories": ["Friends", "Work"],
        "related": [{"value": "Sam", "types": ["spouse"]}],
        "photo": "https://example.com/zoe.jpg",
        "provider_data": {"vcard": {"properties": ["X-ABADR:us"]}},
    }
    sam = {"uid": "sam@x", "kind": "org", "full_name": "Sam's Bakery",
           "phones": [{"number": "+44 20 7946 0000", "types": ["work"]}]}  # fmt: skip
    group = {
        "uid": "club@x",
        "kind": "group",
        "full_name": "Book club",
        "members": ["urn:uuid:zoe@x", "urn:uuid:sam@x", "urn:uuid:not-here@x"],
        "notes": ["Meets on Tuesdays"],
    }
    return [
        book,
        contact_item("seed", "1", zoe, parent=book.usmp_id),
        contact_item("seed", "2", sam, parent=book.usmp_id),
        contact_item("seed", "3", group, parent=book.usmp_id),
    ]


def source(items: list[Item]) -> MemoryConnector:
    return MemoryConnector({"domain": "contacts"}, items=items)


def assert_verified(result: MigrationResult) -> None:
    report = result.report
    assert report is not None
    bad = [i for i in report.items if i.status in (ItemStatus.MISMATCH, ItemStatus.MISSING)]
    assert not bad, bad[:3]
    assert report.ok, report.errors


class TestGoogleContactsConformance(ConnectorConformance):
    finds_written = True
    domain = "contacts"

    @pytest.fixture(autouse=True)
    def _fake(self, people: FakePeople) -> None:
        self.fake = people

    def make_connector(self) -> GoogleContactsConnector:
        return connector()

    def sample_items(self) -> list[Item]:
        return sample()

    def provider_state(self) -> str:
        return self.fake.state()


def seed(fake: FakePeople) -> dict[str, str]:
    friends = fake.add_label("Climbing")
    ana = fake.add_person(
        {
            "names": [
                {
                    "givenName": "Ana",
                    "familyName": "Lima",
                    "phoneticGivenName": "AH-nah",
                    "unstructuredName": "Ana Lima",
                }
            ],
            "emailAddresses": [
                {"value": "ana@example.com", "type": "home"},
                {"value": "ana@x.example.com", "type": "My Club"},
            ],
            "phoneNumbers": [
                {"value": "+1 555 0123", "type": "mobile"},
                {"value": "+1 555 0124", "type": "googleVoice"},
            ],
            "addresses": [{"formattedValue": "Somewhere 5, Lisbon", "type": "work"}],
            "birthdays": [{"date": {"month": 2, "day": 29}}],
            "events": [
                {"date": {"year": 2001, "month": 5, "day": 4}, "type": "anniversary"},
                {"date": {"year": 2020, "month": 1, "day": 1}, "type": "Moved in"},
            ],
            "relations": [{"person": "Rui", "type": "domesticPartner"}],
            "userDefined": [{"key": "Shoe size", "value": "38"}],
            "genders": [{"value": "female", "formattedValue": "Female"}],
            "imClients": [{"username": "ana.l", "protocol": "skype", "type": "home"}],
            "biographies": [{"value": "Climbs.", "contentType": "TEXT_PLAIN"}],
            "clientData": [{"key": "other-app", "value": "42"}],
            "photos": [{"url": "https://lh3.example/ana=s100"}],
        },
        groups=[friends, "contactGroups/starred", "contactGroups/family"],
    )
    bare = fake.add_person({"organizations": [{"name": "Plumbers Ltd", "title": "Owner"}]})
    return {"ana": ana, "bare": bare, "climbing": friends}


class TestReading:
    def test_maps_google_contacts(self, people: FakePeople) -> None:
        ids = seed(people)
        records = list(connector().open_reader().read("contacts"))

        book, *contacts = records
        assert book.item.type == "address_book"
        assert book.item.payload == {"name": "Google Contacts"}
        ana = next(r for r in contacts if r.item.source.native_id == ids["ana"])
        payload: Any = ana.item.payload
        assert payload["uid"] == ids["ana"]
        assert payload["full_name"] == "Ana Lima"
        assert payload["name"] == {"given": "Ana", "family": "Lima"}
        assert payload["emails"] == [
            {"address": "ana@example.com", "types": ["home"]},
            {"address": "ana@x.example.com", "label": "My Club"},
        ]
        assert payload["phones"] == [
            {"number": "+1 555 0123", "types": ["cell"]},
            {"number": "+1 555 0124", "label": "googleVoice"},
        ]
        assert payload["addresses"] == [{"street": "Somewhere 5, Lisbon", "types": ["work"]}]
        assert payload["birthday"] == "--02-29"
        assert payload["anniversary"] == "2001-05-04"
        assert payload["online_services"] == [
            {"uri": "skype:ana.l", "service": "skype", "types": ["home"]}
        ]
        assert payload["notes"] == ["Climbs."]
        assert payload["categories"] == ["Climbing"]
        assert payload["photo"] == "https://lh3.example/ana=s100"
        google = payload["provider_data"]["google"]
        assert google["memberships"] == ["family", "starred"]  # Google's own labels
        assert google["userDefined"] == [{"key": "Shoe size", "value": "38"}]
        assert google["genders"] == [{"value": "female"}]
        assert google["events"] == [
            {"date": {"year": 2020, "month": 1, "day": 1}, "type": "Moved in"}
        ]
        assert google["clientData"] == [{"key": "other-app", "value": "42"}]
        # What the model holds only in part is also kept as Google has it.
        assert google["names"][0]["phoneticGivenName"] == "AH-nah"
        assert google["relations"] == [{"person": "Rui", "type": "domesticPartner"}]
        assert "metadata" not in json.dumps(google)
        assert ana.raw is not None and b"phoneticGivenName" in ana.raw
        bare = next(r for r in contacts if r.item.source.native_id == ids["bare"])
        assert bare.item.payload["organizations"] == [{"name": "Plumbers Ltd"}]
        assert bare.item.payload["titles"] == ["Owner"]
        assert "photo" not in bare.item.payload  # Google's placeholder is no photo

    def test_reading_only_reads(self, people: FakePeople) -> None:
        seed(people)
        before = people.state()
        reader = connector().open_reader()

        records = list(reader.read("contacts"))
        nothing = list(reader.read("calendar"))

        assert records and not nothing
        assert people.state() == before
        assert {m for m, _ in people.log} == {"GET"}
        with pytest.raises(ConnectorError, match="read-only"):
            reader._api.call("POST", "/people:batchCreateContacts", body={})  # type: ignore[attr-defined]

    def test_google_contacts_survive_a_trip_through_vcard(
        self, people: FakePeople, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ids = seed(people)
        original = people.people[ids["ana"]]
        out = tmp_path / "out"
        first = migrate(connector(), VcardConnector({"path": str(out)}),
                        bundle_path=tmp_path / "a.usmp", domain="contacts")  # fmt: skip
        assert_verified(first)

        other = FakePeople()
        monkeypatch.setattr(
            GoogleContactsConnector, "session_for", staticmethod(lambda a, w: other.session)
        )
        people.__exit__()
        with other:
            back = migrate(VcardConnector({"path": str(out)}), connector(),
                           bundle_path=tmp_path / "b.usmp", domain="contacts")  # fmt: skip
            assert_verified(back)
            again = next(
                p for p in other.people.values()
                if any(e.get("value") == "ana@example.com" for e in p.get("emailAddresses", []))
            )  # fmt: skip
            labels = {g["resourceName"]: str(g.get("formattedName")) for g in other.groups.values()}
        people.__enter__()

        def fields(person: dict[str, Any]) -> dict[str, Any]:
            skip = {"resourceName", "etag", "clientData", "memberships", "photos"}
            return {k: v for k, v in person.items() if k not in skip}

        assert fields(again) == fields(original)
        kept = [e for e in again["clientData"] if not e["key"].startswith("usmp")]
        assert kept == [{"key": "other-app", "value": "42", "metadata": kept[0]["metadata"]}]
        groups = sorted(labels[m] for m in FakePeople.members_of(again))
        # Google's old Family label cannot be set by apps: it is kept, and comes back on reading.
        assert groups == ["Climbing", "My Contacts", "Starred"]


class TestWriting:
    def test_everything_comes_back_exactly(self, people: FakePeople, tmp_path: Path) -> None:
        result = migrate(source(sample()), connector(), bundle_path=tmp_path / "a.usmp")

        assert_verified(result)
        assert result.report is not None
        lost = {(x.usmp_id, x.field) for x in result.report.losses}
        book = sample()[0]
        assert lost == {(book.usmp_id, "name"), (book.usmp_id, "description")}
        zoe = next(p for p in people.people.values() if p.get("nicknames"))
        # It looks right in Google Contacts too.
        assert zoe["names"][0]["givenName"] == "Zoë"
        assert [e["type"] for e in zoe["emailAddresses"]] == ["home", "work", "Gym buddy"]
        assert [p["type"] for p in zoe["phoneNumbers"]] == ["mobile", "homeFax"]
        assert zoe["organizations"][0] == {
            "name": "Acme, Inc.", "department": "R&D, Lab 2", "title": "Engineer",
            "jobDescription": "Lead", "metadata": zoe["organizations"][0]["metadata"],
        }  # fmt: skip
        assert zoe["biographies"][0]["value"].endswith("\n\nA second note")
        labels = {g["resourceName"]: str(g.get("formattedName")) for g in people.groups.values()}
        assert sorted(labels[m] for m in FakePeople.members_of(zoe)) == [
            "Book club",
            "Friends",
            "My Contacts",
            "Work",
        ]

    def test_rerun_writes_nothing(self, people: FakePeople, tmp_path: Path) -> None:
        migrate(source(sample()), connector(), bundle_path=tmp_path / "a.usmp")
        before = people.state()

        again = migrate(source(sample()), connector(), bundle_path=tmp_path / "b.usmp")

        assert_verified(again)
        assert again.report is not None
        assert all(i.already_present for i in again.report.items)
        assert people.state() == before

    def test_synthetic_address_book_round_trip(self, people: FakePeople, tmp_path: Path) -> None:
        items = contacts_items(1000)
        vcf = tmp_path / "test-contacts.vcf"
        write = migrate(source(items), VcardConnector({"path": str(vcf)}),
                        bundle_path=tmp_path / "0.usmp")  # fmt: skip
        assert_verified(write)

        into = migrate(VcardConnector({"path": str(vcf)}), connector(),
                       bundle_path=tmp_path / "1.usmp", domain="contacts")  # fmt: skip
        out = tmp_path / "back.vcf"
        back = migrate(connector(), VcardConnector({"path": str(out)}),
                       bundle_path=tmp_path / "2.usmp", domain="contacts")  # fmt: skip

        assert_verified(into)
        assert_verified(back)
        assert into.report is not None
        assert len(into.report.items) == 1001
        assert {x.field for x in into.report.losses} == {"name"}  # Google's one contacts list
        assert len(people.people) == 980
        # 20 group cards and 5 categories.
        user_labels = [g for g in people.groups.values() if g["groupType"] == "USER_CONTACT_GROUP"]
        assert len(user_labels) == 25
        before = {r.item.payload["uid"]: r.item.payload for r in _read_vcf(vcf)}
        after = {r.item.payload["uid"]: r.item.payload for r in _read_vcf(out)}
        assert after == before

    def test_interrupted_migration_resumes_without_duplicates(
        self, people: FakePeople, tmp_path: Path
    ) -> None:
        items = contacts_items(450)
        bundle = tmp_path / "a.usmp"
        # The second batch of 200 is refused: writing stops after the first.
        people.fail_next = []
        calls = {"n": 0}
        original = people._route

        def refuse_second(method: str, path: str, query: Any, body: Any) -> tuple[int, Any]:
            if path == "/people:batchCreateContacts":
                calls["n"] += 1
                if calls["n"] == 2:
                    return 400, {"error": "quota"}
            return original(method, path, query, body)

        people._route = refuse_second  # type: ignore[method-assign]
        first = migrate(source(items), connector(), bundle_path=bundle)
        assert first.report is not None and not first.report.ok

        people._route = original  # type: ignore[method-assign]
        second = resume(connector(), bundle_path=bundle)

        assert_verified(second)
        uids = [
            next(e["value"] for e in p["clientData"] if e["key"] == "usmp_uid")
            for p in people.people.values()
        ]
        assert len(uids) == len(set(uids)) == 441

    def test_lost_answers_never_duplicate_contacts(
        self, people: FakePeople, tmp_path: Path
    ) -> None:
        people.lose_answers = [(":batchCreateContacts", 503), ("/contactGroups", 503)]

        result = migrate(source(sample()), connector(), bundle_path=tmp_path / "a.usmp")

        assert_verified(result)
        assert len(people.people) == 2
        names = [g.get("name") for g in people.groups.values()]
        assert len(names) == len(set(names))

    def test_label_names_already_taken(self, people: FakePeople, tmp_path: Path) -> None:
        people.add_label("Book club", clientData=[
            {"key": "usmp_id", "value": "usmp:00000000-0000-0000-0000-000000000001"}])  # fmt: skip
        people.add_label("work")  # an existing category, by another spelling

        result = migrate(source(sample()), connector(), bundle_path=tmp_path / "a.usmp")

        assert_verified(result)
        names = sorted(str(g.get("name")) for g in people.groups.values()
                       if g["groupType"] == "USER_CONTACT_GROUP")  # fmt: skip
        assert names == ["Book club", "Book club (2)", "Friends", "Work (2)", "work"]

    def test_edits_made_in_google_win(self, people: FakePeople, tmp_path: Path) -> None:
        migrate(source(sample()), connector(), bundle_path=tmp_path / "a.usmp")
        zoe = next(p for p in people.people.values() if p.get("nicknames"))
        zoe["phoneNumbers"][0]["value"] = "+1 555 0199"

        records = list(connector().open_reader().read("contacts"))

        payload: Any = next(r.item.payload for r in records if r.item.payload.get("uid") == "zoe@x")
        assert payload["phones"][0] == {"number": "+1 555 0199", "types": ["cell"]}
        assert payload["emails"][0] == {"address": "zoe@example.com", "types": ["home"], "pref": 1}

    def test_photos(self, people: FakePeople, tmp_path: Path) -> None:
        book = address_book_item("seed", "b", {"name": "Work"})
        big = "data:image/png;base64," + base64.b64encode(b"x" * 9000).decode()
        items = [
            book,
            contact_item("seed", "1", {"uid": "a@x", "full_name": "A", "photo": PHOTO},
                         parent=book.usmp_id),
            contact_item("seed", "2", {"uid": "b@x", "full_name": "B", "photo": big},
                         parent=book.usmp_id),
        ]  # fmt: skip
        preview = migrate(source(items), connector(), bundle_path=tmp_path / "p", dry_run=True)
        result = migrate(source(items), connector(), bundle_path=tmp_path / "a.usmp")

        assert_verified(result)
        assert result.report is not None
        photo_losses = [x for x in result.report.losses if x.field == "photo"]
        assert [x.usmp_id for x in photo_losses] == [items[2].usmp_id]
        assert TOO_LARGE in str(photo_losses[0].detail)
        assert photo_losses[0] in preview.preview.losses
        uploaded = [p["photos"][0]["url"] for p in people.people.values()]
        assert all(not url.endswith("default") for url in uploaded)

    def test_too_large_to_keep_is_declared_before_writing(
        self, people: FakePeople, tmp_path: Path
    ) -> None:
        book = address_book_item("seed", "b", {"name": "Work"})
        huge = {"vcard": {"properties": [f"X-NOTE-{n}:{'x' * 100}" for n in range(100)]}}
        item = contact_item("seed", "1", {"uid": "a@x", "full_name": "A", "provider_data": huge},
                            parent=book.usmp_id)  # fmt: skip

        preview = migrate(source([book, item]), connector(), bundle_path=tmp_path / "p",
                          dry_run=True)  # fmt: skip
        result = migrate(source([book, item]), connector(), bundle_path=tmp_path / "a.usmp")

        shown = [(x.field, x.detail) for x in preview.preview.losses if x.usmp_id == item.usmp_id]
        assert shown == [("provider_data", TOO_LARGE)]
        assert result.report is not None and result.report.ok
        status = next(i.status for i in result.report.items if i.usmp_id == item.usmp_id)
        assert status is ItemStatus.VERIFIED_WITH_DECLARED_LOSS

    def test_rejects_other_items(self, people: FakePeople) -> None:
        event = Item.create(connector="x", native_id="1", domain="calendar", type="event",
                            schema_version=1, payload={})  # fmt: skip
        writer = connector().open_writer()
        with pytest.raises(ConnectorError, match="cannot write calendar/event"):
            list(writer.write([event]))
        nothing = list(writer.write([sample()[0]]))
        assert [r.native_id for r in nothing] == [BOOK_ID]
        other_domain = list(writer.read_back("calendar", [BOOK_ID]))
        assert other_domain == []


class TestUndo:
    def test_removes_only_what_the_migration_created(
        self, people: FakePeople, tmp_path: Path
    ) -> None:
        mine = people.add_person({"names": [{"givenName": "Mine"}]})
        bundle = tmp_path / "a.usmp"
        migrate(source(sample()), connector(), bundle_path=bundle)
        before_labels = {g.get("name") for g in people.groups.values()}
        assert {"Friends", "Work", "Book club"} <= before_labels

        result = undo(connector(), bundle_path=bundle)

        assert result.report is not None
        outcomes = {i.usmp_id: i.outcome for i in result.report.items}
        _, zoe, sam, group = sample()
        assert outcomes[zoe.usmp_id] is UndoOutcome.REMOVED
        assert outcomes[sam.usmp_id] is UndoOutcome.REMOVED
        assert outcomes[group.usmp_id] is UndoOutcome.REMOVED
        assert list(people.people) == [mine]
        user_labels = [g for g in people.groups.values() if g["groupType"] == "USER_CONTACT_GROUP"]
        assert user_labels == []

    def test_keeps_what_lost_its_mark_and_labels_still_in_use(
        self, people: FakePeople, tmp_path: Path
    ) -> None:
        bundle = tmp_path / "a.usmp"
        migrate(source(sample()), connector(), bundle_path=bundle)
        record = read_progress(bundle)
        assert record is not None
        book, zoe, sam, group = (
            Removal(i.usmp_id, record[1][i.usmp_id].native_id, i.type, record[1][i.usmp_id].created)
            for i in sample()
        )
        people.people[sam.native_id]["clientData"] = []
        mine = people.add_person({"names": [{"givenName": "Mine"}]},
                                 groups=[next(r for r, g in people.groups.items()
                                              if g.get("name") == "Work")])  # fmt: skip
        gone = Removal(zoe.usmp_id, "people/c999999", "contact")
        writer = connector().open_writer()

        results = list(writer.remove("contacts", [book, zoe, sam, group, gone]))
        nothing = list(writer.remove("calendar", [zoe]))

        outcomes = {(r.usmp_id, r.outcome, r.reason) for r in results}
        assert (zoe.usmp_id, RemovalOutcome.REMOVED, None) in outcomes
        assert (zoe.usmp_id, RemovalOutcome.ALREADY_GONE, None) in outcomes
        assert (sam.usmp_id, RemovalOutcome.KEPT, NOT_MARKED) in outcomes
        assert (group.usmp_id, RemovalOutcome.REMOVED, None) in outcomes
        assert (book.usmp_id, RemovalOutcome.KEPT, gcontacts.ONE_LIST) in outcomes
        assert nothing == []
        names = sorted(str(g.get("name")) for g in people.groups.values()
                       if g["groupType"] == "USER_CONTACT_GROUP")  # fmt: skip
        assert names == ["Work"]  # "Friends" was emptied and removed; "Work" is still used
        assert mine in people.people

        again = list(writer.remove("contacts", [group]))
        assert [(r.outcome) for r in again] == [RemovalOutcome.ALREADY_GONE]
        stranger = people.add_label("Theirs")
        theirs = list(writer.remove("contacts", [Removal(group.usmp_id, stranger, "contact")]))
        assert [(r.outcome, r.reason) for r in theirs] == [(RemovalOutcome.KEPT, NOT_MARKED)]


class TestErrors:
    def test_api_not_enabled_says_how_to_enable_it(self, people: FakePeople) -> None:
        people.disabled = True
        with pytest.raises(ConnectorError) as caught:
            list(connector().open_reader().read("contacts"))
        message = str(caught.value)
        assert "People API is not enabled" in message
        assert "https://console.cloud.google.com/apis/library/people.googleapis.com" in message

    @pytest.mark.parametrize(
        ("status", "text", "message"),
        [
            (401, "unauthorized", "run `usmp auth google --contacts` again"),
            (
                403,
                "ACCESS_TOKEN_SCOPE_INSUFFICIENT: insufficient scopes",
                "usmp auth google --contacts --write",
            ),
            (400, "bad", "Google Contacts error 400"),
        ],
    )
    def test_errors_are_explained(
        self, people: FakePeople, status: int, text: str, message: str
    ) -> None:
        people.fail_next = [(status, text)]
        with pytest.raises(ConnectorError, match=message.replace("`", ".")):
            list(connector().open_reader().read("contacts"))

    def test_contacts_that_cannot_be_saved(self, people: FakePeople) -> None:
        original = people._route

        def save_nothing(method: str, path: str, query: Any, body: Any) -> tuple[int, Any]:
            if path == "/people:batchCreateContacts":
                return 200, {"createdPeople": []}
            return original(method, path, query, body)

        people._route = save_nothing  # type: ignore[method-assign]
        with pytest.raises(ConnectorError, match="did not save 1 contacts"):
            list(connector().open_writer().write(sample()[2:3]))

    def test_photo_kept_only_if_google_takes_it(self, people: FakePeople, tmp_path: Path) -> None:
        book = address_book_item("seed", "b", {"name": "Work"})
        item = contact_item("seed", "1", {"uid": "a@x", "photo": PHOTO}, parent=book.usmp_id)
        original = people._route

        def refuse(method: str, path: str, query: Any, body: Any) -> tuple[int, Any]:
            if path.endswith(":updateContact"):
                return 400, {"error": "nope"}
            return original(method, path, query, body)

        people._route = refuse  # type: ignore[method-assign]
        with pytest.raises(ConnectorError, match="refused to keep the photo"):
            list(connector().open_writer().write([book, item]))


class TestSignIn:
    def test_tokens_are_separate_from_the_calendar(self) -> None:
        assert gcal.token_account("me", True) == "me:write"
        assert gcal.token_account("me", True, contacts=True) == "me:contacts-write"
        assert gcal.token_account("me", False, contacts=True) == "me:contacts-read"

    def test_not_signed_in(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(gcal.credentials, "get_secret", lambda *a: None)

        with pytest.raises(
            ConnectorError,
            match=r"not signed in to Google for contacts as me@example\.com: run "
            r"`usmp auth google --client-secrets client_secret\.json --contacts --write`",
        ):
            gcal.session_factory("me@example.com", write=True, contacts=True)()

    def test_cli_sign_in(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        secrets = tmp_path / "client.json"
        secrets.write_text("{}")
        stored: dict[str, str] = {}
        calls: list[tuple[bool, bool]] = []

        def fake_sign_in(
            path: str, write: bool, open_browser: bool, contacts: bool = False
        ) -> tuple[str, str]:
            calls.append((write, contacts))
            return "me@gmail.com", "TOKEN"

        monkeypatch.setattr(gcal, "sign_in", fake_sign_in)
        monkeypatch.setattr(
            "usmp.sdk.credentials.set_secret", lambda c, a, s: stored.update({f"{c}:{a}": s})
        )

        result = CliRunner().invoke(
            app, ["auth", "google", "--client-secrets", str(secrets), "--contacts", "--write"]
        )

        assert result.exit_code == 0, result.output
        assert stored == {"google:me@gmail.com:contacts-write": "TOKEN"}
        assert calls == [(True, True)]
        assert "Google Contacts" in result.output
        assert "google_contacts:account=me@gmail.com" in result.output

    def test_sign_in_reads_the_account(self, monkeypatch: pytest.MonkeyPatch) -> None:
        scopes: list[list[str]] = []

        class Creds:
            def to_json(self) -> str:
                return "TOKEN"

        class Flow:
            @staticmethod
            def from_client_secrets_file(path: str, scopes: list[str], **_: Any) -> "Flow":
                seen.append(scopes)
                return Flow()

            def run_local_server(self, **_: Any) -> Creds:
                return Creds()

        class Session:
            def __init__(self, creds: Creds) -> None:
                pass

            def get(self, url: str, timeout: int) -> Any:
                class Answer:
                    status_code = 200 if url == gcal.USERINFO else 404

                    @staticmethod
                    def json() -> dict[str, str]:
                        return {"email": "me@gmail.com"}

                return Answer()

        seen = scopes
        import google.auth.transport.requests as transport
        import google_auth_oauthlib.flow as flow_module  # type: ignore[import-untyped]

        monkeypatch.setattr(flow_module, "InstalledAppFlow", Flow)
        monkeypatch.setattr(transport, "AuthorizedSession", Session)

        account, token = gcal.sign_in("client.json", write=True, contacts=True)

        assert (account, token) == ("me@gmail.com", "TOKEN")
        assert scopes == [[gcal.CONTACTS_WRITE_SCOPE, gcal.EMAIL_SCOPE]]

    def test_sign_in_without_the_contacts_permission_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class Creds:
            granted_scopes = (gcal.EMAIL_SCOPE, "openid")

        class Flow:
            @staticmethod
            def from_client_secrets_file(path: str, scopes: list[str], **_: Any) -> "Flow":
                return Flow()

            def run_local_server(self, **_: Any) -> Creds:
                return Creds()

        import google_auth_oauthlib.flow as flow_module

        monkeypatch.setattr(flow_module, "InstalledAppFlow", Flow)

        with pytest.raises(ConnectorError, match="did not give access to your contacts"):
            gcal.sign_in("client.json", write=True, contacts=True)


def test_info_label_defaults_to_account() -> None:
    assert connector().info().label == "me@example.com"


def _read_vcf(path: Path) -> list[Any]:
    return [
        r
        for r in VcardConnector({"path": str(path)}).open_reader().read("contacts")
        if r.item.type == "contact"
    ]
