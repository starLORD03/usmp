from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from typer.testing import CliRunner

from usmp.cli.app import app
from usmp.connectors import _vcard
from usmp.connectors.memory import MemoryConnector
from usmp.connectors.vcard import VcardConnector
from usmp.core.bundle import BundleReader
from usmp.core.engine import migrate
from usmp.core.models import Item, ItemStatus, LossReason
from usmp.domains.contacts import address_book_item, canonicalize, contact_item
from usmp.sdk.connector import ConnectorError, ExportRecord
from usmp.testing import ConnectorConformance
from usmp.testing.synthetic_contacts import contacts_items
from usmp.testing.synthetic_contacts import main as synthetic_main

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "vcard"


def read(path: Path) -> list[ExportRecord]:
    return list(VcardConnector({"path": str(path)}).open_reader().read("contacts"))


def contacts(records: list[ExportRecord]) -> dict[str, dict[str, Any]]:
    return {str(r.item.payload["uid"]): r.item.payload for r in records if r.item.type == "contact"}


def losses(records: list[ExportRecord]) -> set[tuple[str, str]]:
    return {(loss.field, loss.detail or "") for r in records for loss in r.losses}


class TestReadingRealWorldExports:
    def test_apple_contacts(self) -> None:
        records = read(FIXTURES / "apple.vcf")
        by_uid = contacts(records)
        zoe = by_uid["apple-1@example.com"]

        assert records[0].item.payload == {"name": "apple"}
        assert zoe["full_name"] == "Dr. Zoë García"
        assert zoe["name"] == {
            "prefixes": "Dr.", "given": "Zoë", "additional": "Ann,Marie", "family": "García"
        }  # fmt: skip
        assert zoe["organizations"] == [{"name": "Acme, Inc.", "units": ["R&D"]}]
        assert zoe["emails"] == [
            {"address": "zoe@example.com", "pref": 1, "label": "_$!<Other>!$_"},
            {"address": "zoe@work.example.com", "types": ["work"]},
        ]
        assert zoe["phones"] == [{"number": "+1 555 0100", "types": ["cell", "voice"], "pref": 1}]
        assert zoe["addresses"][0]["street"] == "1 Main St\nApt 2"
        assert zoe["urls"] == [
            {"uri": "http://example.com/zoe", "pref": 1, "label": "_$!<HomePage>!$_"}
        ]
        assert zoe["online_services"] == [
            {"uri": "skype:zoe.example", "service": "Skype", "types": ["home"], "pref": 1}
        ]
        assert zoe["birthday"] == "--03-15"
        assert zoe["notes"] == ["Line 1\nLine 2; semi, comma \\ back"]
        assert zoe["photo"] == "data:image/jpeg;base64,/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAP//"
        assert zoe["provider_data"] == {
            "vcard": {
                "properties": [
                    "item2.X-ABADR:us",
                    "X-SOCIALPROFILE;type=twitter:x-apple:zoe",
                    "X-ABUID:apple-1@example.com:ABPerson",
                ]
            }
        }
        assert by_uid["apple-group-1"]["kind"] == "group"
        assert by_uid["apple-group-1"]["members"] == ["urn:uuid:apple-1@example.com"]
        assert by_uid["apple-org-1"]["kind"] == "org"
        assert losses(records) == set()

    def test_google_contacts(self) -> None:
        sam = contacts(read(FIXTURES / "google.vcf"))
        (card,) = sam.values()

        assert card["nicknames"] == ["Sammy"]
        assert card["birthday"] == "1990-07-04"
        assert card["anniversary"] == "2015-06-20"
        assert card["categories"] == ["Family", "myContacts"]
        # A label whose property the model has no field for stays with it.
        assert card["provider_data"]["vcard"]["properties"] == [
            "item1.X-ABDATE:2001-01-01",
            "item1.X-ABLabel:first met",
        ]

    def test_outlook_vcard_21(self) -> None:
        records = read(FIXTURES / "outlook.vcf")
        (card,) = contacts(records).values()

        assert card["name"] == {"given": "Jürgen", "family": "Müller"}
        assert card["phones"] == [{"number": "+49 30 5550100", "types": ["voice", "work"]}]
        assert card["emails"] == [{"address": "juergen@example.com", "pref": 1}]
        assert card["organizations"] == [{"name": "Initech", "units": ["Sales"]}]
        assert ("uid", "card had no UID; one was generated from its contents") in losses(records)
        assert read(FIXTURES / "outlook.vcf")[1].item.payload["uid"] == card["uid"]

    def test_vcard_40(self) -> None:
        records = read(FIXTURES / "v4.vcf")
        (team,) = contacts(records).values()

        assert team["kind"] == "group"
        assert team["emails"] == [{"address": "team@example.com", "types": ["work"], "pref": 2}]
        assert team["phones"] == [{"number": "+1-555-0100", "types": ["cell", "voice"]}]
        assert team["birthday"] == "--02-29"
        assert team["anniversary"] == "2010-06-15"
        assert team["related"] == [{"value": "Sam", "types": ["friend"]}]
        assert team["photo"] == "data:image/png;base64,iVBORw0KGgo="
        assert team["provider_data"] == {"vcard": {"properties": ["GENDER:F"]}}
        assert ("emails", "EMAIL parameter(s) PID not kept") in losses(records)

    def test_originals_are_kept_for_the_bundle(self) -> None:
        records = read(FIXTURES / "apple.vcf")
        assert records[1].raw is not None and b"X-ABUID" in records[1].raw
        assert records[1].raw_name is not None and records[1].raw_name.endswith(".vcf")

    def test_directory_is_one_address_book_per_file(self) -> None:
        records = read(FIXTURES)
        books = [r.item.payload["name"] for r in records if r.item.type == "address_book"]
        assert books == ["apple", "google", "outlook", "v4"]


class TestOddInput:
    def write(self, tmp_path: Path, text: str) -> Path:
        path = tmp_path / "odd.vcf"
        path.write_text(text, encoding="utf-8")
        return path

    def test_repeated_uids_get_their_own_native_ids(self, tmp_path: Path) -> None:
        card = "BEGIN:VCARD\nVERSION:3.0\nUID:same\nFN:{}\nEND:VCARD\n"
        records = read(self.write(tmp_path, card.format("A") + card.format("B")))
        assert [r.item.source.native_id for r in records[1:]] == ["odd.vcf#same", "odd.vcf#same#2"]

    def test_damaged_lines_and_provider_data_are_declared(self, tmp_path: Path) -> None:
        text = (
            "BEGIN:VCARD\nVERSION:3.0\nUID:u\nnot a property\nX-USMP-PROVIDER-DATA:!!\nEND:VCARD\n"
        )
        found = losses(read(self.write(tmp_path, text)))
        assert ("provider_data", "a line that is not a vCard property was skipped") in found
        assert ("provider_data", "X-USMP-PROVIDER-DATA is damaged and was skipped") in found

    def test_values_that_are_not_dates_are_kept_as_written(self, tmp_path: Path) -> None:
        text = "BEGIN:VCARD\nVERSION:3.0\nUID:u\nBDAY:sometime in May\nBDAY:2026-02-30\nEND:VCARD\n"
        (card,) = contacts(read(self.write(tmp_path, text))).values()
        assert "birthday" not in card
        assert card["provider_data"]["vcard"]["properties"] == [
            "BDAY:sometime in May",
            "BDAY:2026-02-30",
        ]

    def test_second_values_are_kept_and_empty_ones_skipped(self, tmp_path: Path) -> None:
        text = (
            "BEGIN:VCARD\nVERSION:3.0\nUID:u\nFN:One\nFN:Two\nEMAIL:\nTEL;TYPE=CELL:\n"
            "BDAY;VALUE=date-time:2000-01-02T03:04:05\nNOTE;LANGUAGE=en:Hi\nEND:VCARD\n"
        )
        records = read(self.write(tmp_path, text))
        (card,) = contacts(records).values()
        assert card["full_name"] == "One"
        assert card["provider_data"]["vcard"]["properties"] == [
            "FN:Two",
            "BDAY;VALUE=date-time:2000-01-02T03:04:05",
        ]
        assert "emails" not in card and "phones" not in card and "birthday" not in card
        assert ("notes", "NOTE parameter(s) LANGUAGE not kept") in losses(records)

    def test_text_outside_cards_and_nested_cards_are_ignored(self, tmp_path: Path) -> None:
        text = (
            "junk\nBEGIN:VCARD\nVERSION:2.1\nUID:outer\nAGENT:\nBEGIN:VCARD\nUID:inner\n"
            "END:VCARD\nEND:VCARD\n"
        )
        path = self.write(tmp_path, text)

        assert list(contacts(read(path))) == ["outer"]

    def test_latin_1_files_are_read(self, tmp_path: Path) -> None:
        path = tmp_path / "old.vcf"
        path.write_bytes("BEGIN:VCARD\nUID:u\nFN:Zoë\nEND:VCARD\n".encode("latin-1"))
        assert contacts(read(path))["u"]["full_name"] == "Zoë"

    def test_missing_path(self, tmp_path: Path) -> None:
        with pytest.raises(ConnectorError, match="does not exist"):
            VcardConnector({"path": str(tmp_path / "nope.vcf")}).open_reader()

    def test_invalid_card_names_the_file(self, tmp_path: Path) -> None:
        text = "BEGIN:VCARD\nVERSION:4.0\nUID:u\nMEMBER:urn:uuid:a\nEND:VCARD\n"
        with pytest.raises(ConnectorError, match=r"odd\.vcf: card u cannot be represented"):
            read(self.write(tmp_path, text))

    def test_other_domains_read_nothing(self) -> None:
        reader = VcardConnector({"path": str(FIXTURES)}).open_reader()
        assert list(reader.read("calendar")) == []


# --- Writing -----------------------------------------------------------------------------------


def sample() -> list[Item]:
    book = address_book_item("seed", "b", {"name": "Friends"})
    return [
        book,
        contact_item(
            "seed",
            "1",
            {
                "uid": "s1@example.com",
                "full_name": "Zoë García",
                "name": {"given": "Zoë", "family": "García", "additional": "Ann,Marie"},
                "emails": [
                    {"address": "zoe@example.com", "types": ["home"], "pref": 1},
                    {"address": "z@example.com", "label": "Gym, buddy", "pref": 3},
                ],
                "phones": [{"number": "+1 555 0100", "types": ["cell"]}],
                "addresses": [{"street": "1 Main St\nApt 2", "locality": "Springfield"}],
                "organizations": [{"name": "Acme, Inc.", "units": ["R&D", "Lab; 2"]}],
                "birthday": "--03-15",
                "anniversary": "2010-06-15",
                "notes": ["a\\b, c; d"],
                "categories": ["Friends"],
                "online_services": [{"uri": "skype:zoe", "service": "Skype; Inc"}],
                "photo": "data:image/png;base64,iVBORw0KGgo=",
                "related": [{"value": "Sam", "types": ["spouse"]}],
                "provider_data": {
                    "google": {"etag": "x"},
                    "vcard": {"properties": ["item1.X-ABADR:us", "GENDER:F"]},
                },
            },
            parent=book.usmp_id,
        ),
        contact_item(
            "seed",
            "2",
            {"uid": "g1", "kind": "group", "full_name": "Club", "members": ["urn:uuid:s1"]},
            parent=book.usmp_id,
        ),
        contact_item(
            "seed", "3", {"uid": "o1", "kind": "org", "full_name": "Globex"}, parent=book.usmp_id
        ),
        contact_item(
            "seed",
            "4",
            {"uid": "l1", "kind": "location", "photo": "https://x/p.jpg"},
            parent=book.usmp_id,
        ),
    ]


class TestVcardConformance(ConnectorConformance):
    finds_written = True
    domain = "contacts"

    @pytest.fixture(autouse=True)
    def _dir(self, tmp_path: Path) -> None:
        self.path = tmp_path / "out"
        self.path.mkdir()

    def make_connector(self) -> VcardConnector:
        return VcardConnector({"path": str(self.path)})

    def sample_items(self) -> list[Item]:
        return sample()

    def provider_state(self) -> Any:
        return {p.name: p.read_bytes() for p in self.path.glob("*.vcf")}


class TestWriting:
    def test_cards_are_vcard_30_with_markers(self, tmp_path: Path) -> None:
        items = sample()
        list(VcardConnector({"path": str(tmp_path)}).open_writer().write(items))
        text = (tmp_path / "Friends.vcf").read_bytes().decode()

        assert text.count("BEGIN:VCARD") == 4
        assert "VERSION:3.0\r\n" in text
        assert f"X-USMP-ID:{items[1].usmp_id}" in text
        assert f"X-USMP-ADDRESSBOOK-ID:{items[0].usmp_id}" in text
        assert "N:García;Zoë;Ann,Marie;;\r\n" in text
        assert "X-ADDRESSBOOKSERVER-KIND:group" in text and "X-ABShowAs:COMPANY" in text
        # item1 is taken by a kept property, so the label goes into another group.
        assert "item2.EMAIL;TYPE=INTERNET;PREF=3:z@example.com" in text
        assert "item2.X-ABLabel:Gym\\, buddy" in text
        assert all(len(line.encode()) <= 75 for line in text.split("\r\n"))

    def test_long_lines_fold_without_splitting_characters(self) -> None:
        folded = _vcard.fold("NOTE:" + "é" * 100)
        parts = folded.split("\r\n ")
        assert all(len(p.encode()) <= 75 for p in parts)
        assert "".join(parts) == "NOTE:" + "é" * 100

    def test_contacts_without_a_book_go_to_a_default_file(self, tmp_path: Path) -> None:
        card = contact_item("s", "1", {"uid": "u"})
        (result,) = VcardConnector({"path": str(tmp_path)}).open_writer().write([card])
        assert result.native_id == "Contacts.vcf#u"
        assert "X-USMP-ADDRESSBOOK-ID" not in (tmp_path / "Contacts.vcf").read_text()

    def test_unsafe_book_names_are_cleaned_and_declared(self, tmp_path: Path) -> None:
        book = address_book_item("s", "b", {"name": "Work/Home: 2026"})
        connector = VcardConnector({"path": str(tmp_path)})
        (expected,) = connector.expected_losses([book])
        (result,) = connector.open_writer().write([book])
        assert result.native_id == "Work-Home-2026.vcf"
        assert list(result.losses) == [expected]
        assert expected.detail == "stored as 'Work-Home-2026.vcf'"

    def test_names_already_taken_get_a_number(self, tmp_path: Path) -> None:
        (tmp_path / "Friends.vcf").write_text("")
        books = [address_book_item("s", str(n), {"name": "Friends", "description": str(n)})
                 for n in range(2)]  # fmt: skip
        connector = VcardConnector({"path": str(tmp_path)})
        predicted = [x.detail for x in connector.expected_losses(books)]
        results = list(connector.open_writer().write(books))
        assert [r.native_id for r in results] == ["Friends (2).vcf", "Friends (3).vcf"]
        assert predicted == ["stored as 'Friends (2).vcf'", "stored as 'Friends (3).vcf'"]

    def test_single_file_takes_one_book(self, tmp_path: Path) -> None:
        books = [address_book_item("s", str(n), {"name": f"B{n}"}) for n in range(2)]
        writer = VcardConnector({"path": str(tmp_path / "all.vcf")}).open_writer()
        with pytest.raises(ConnectorError, match="single file but the data has several"):
            list(writer.write(books))

    def test_single_file_book_name_comes_from_the_file(self, tmp_path: Path) -> None:
        book = address_book_item("s", "b", {"name": "Friends"})
        connector = VcardConnector({"path": str(tmp_path / "all.vcf")})
        (loss,) = connector.expected_losses([book])
        assert loss.detail == "stored as 'all.vcf'"

    def test_never_overwrites_a_file(self, tmp_path: Path) -> None:
        (tmp_path / "all.vcf").write_text("keep")
        writer = VcardConnector({"path": str(tmp_path / "all.vcf")}).open_writer()
        with pytest.raises(ConnectorError, match="refusing to overwrite"):
            list(writer.write(sample()[:1]))
        assert (tmp_path / "all.vcf").read_text() == "keep"

    def test_adding_to_a_book_written_before_is_refused(self, tmp_path: Path) -> None:
        items = sample()
        connector = VcardConnector({"path": str(tmp_path)})
        list(connector.open_writer().write(items[:2]))
        writer = connector.open_writer()
        found = list(writer.already_written(items, {}))
        assert {r.usmp_id for r in found} == {items[0].usmp_id, items[1].usmp_id}
        with pytest.raises(ConnectorError, match="already holds this address book"):
            list(writer.write(items[2:3]))

    def test_repeated_uids_get_their_own_native_ids(self, tmp_path: Path) -> None:
        cards = [contact_item("s", str(n), {"uid": "same", "full_name": str(n)}) for n in range(2)]
        results = list(VcardConnector({"path": str(tmp_path)}).open_writer().write(cards))
        assert [r.native_id for r in results] == ["Contacts.vcf#same", "Contacts.vcf#same#2"]

    def test_only_contacts_can_be_written(self, tmp_path: Path) -> None:
        event = Item.create(
            connector="s", native_id="1", domain="calendar", type="calendar", schema_version=1,
            payload={"name": "x"},
        )  # fmt: skip
        with pytest.raises(ConnectorError, match="cannot write calendar/calendar"):
            list(VcardConnector({"path": str(tmp_path)}).open_writer().write([event]))

    def test_values_vcard_cannot_hold_are_declared(self, tmp_path: Path) -> None:
        card = contact_item("s", "1", {"uid": "u", "urls": [{"uri": "https://x/a\rb"}]})
        connector = VcardConnector({"path": str(tmp_path)})
        assert [x.field for x in connector.expected_losses([card])] == ["urls"]
        (result,) = connector.open_writer().write([card])
        assert [x.field for x in result.losses] == ["urls"]

    def test_links_keep_backslashes_and_commas(self, tmp_path: Path) -> None:
        uri = "https://x/a\\nb?q=1,2;3"
        card = contact_item("s", "1", {"uid": "u", "urls": [{"uri": uri}]})
        connector = VcardConnector({"path": str(tmp_path)})

        assert list(connector.expected_losses([card])) == []
        list(connector.open_writer().write([card]))
        [back] = [r.item for r in read(tmp_path / "Contacts.vcf") if r.item.type == "contact"]
        assert back.payload["urls"] == [{"uri": uri}]


# --- Round trips -------------------------------------------------------------------------------

_TEXT = st.text(
    alphabet=st.characters(blacklist_categories=("Cs", "Cc"), blacklist_characters="\u2028\u2029")
    | st.sampled_from(["\n", "\\", ",", ";", ":", "n", '"']),
    max_size=20,
)
_TYPES = st.lists(st.sampled_from(["home", "work", "cell", "voice", "fax", "x-custom"]), max_size=3)
_ENTRY = st.fixed_dictionaries(
    {},
    optional={"types": _TYPES, "pref": st.integers(1, 100), "label": _TEXT},
)


_NAME_PARTS = ("prefixes", "given", "additional", "family", "suffixes")
_ADR_PARTS = ("po_box", "extended", "street", "locality", "region", "postal_code", "country")


def _parts(keys: tuple[str, ...]) -> st.SearchStrategy[dict[str, str]]:
    return st.fixed_dictionaries({}, optional=dict.fromkeys(keys, _TEXT))


def _entries(value: str) -> st.SearchStrategy[list[dict[str, Any]]]:
    entry = st.tuples(_ENTRY, _TEXT.filter(str.strip)).map(lambda e: {**e[0], value: e[1]})
    return st.lists(entry, max_size=2)


@st.composite
def contact_payloads(draw: st.DrawFn) -> dict[str, Any]:
    org = st.fixed_dictionaries({"name": _TEXT, "units": st.lists(_TEXT, max_size=2)})
    address = st.tuples(_ENTRY, _parts(_ADR_PARTS)).map(lambda a: {**a[0], **a[1]})
    payload: dict[str, Any] = {
        "uid": draw(st.from_regex(r"[A-Za-z0-9@.:_-]{1,30}", fullmatch=True)),
        "full_name": draw(_TEXT),
        "name": draw(_parts(_NAME_PARTS)),
        "nicknames": draw(st.lists(_TEXT, max_size=2)),
        "organizations": draw(st.lists(org, max_size=2)),
        "titles": draw(st.lists(_TEXT, max_size=2)),
        "notes": draw(st.lists(_TEXT, max_size=2)),
        "categories": draw(st.lists(_TEXT, max_size=3)),
        "emails": draw(_entries("address")),
        "phones": draw(_entries("number")),
        "addresses": draw(st.lists(address, max_size=2)),
    }
    if draw(st.booleans()):
        payload["birthday"] = draw(st.sampled_from(["--02-29", "1990-01-31", "2000-12-01"]))
    if draw(st.booleans()):
        payload["provider_data"] = {"other": {"k": draw(_TEXT)}}
    return canonicalize("contact", payload)


@settings(max_examples=150, suppress_health_check=[HealthCheck.too_slow])
@given(contact_payloads())
def test_any_contact_survives_being_written_and_read(payload: dict[str, Any]) -> None:
    lines = next(_vcard.cards(_vcard.build_vcard(payload)))
    back = canonicalize("contact", _vcard.contact_payload(lines, _vcard.Losses()))
    assert back == payload


@settings(max_examples=50, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(st.lists(_TEXT, min_size=1, max_size=5))
def test_kept_properties_are_written_back_exactly(tmp_path: Path, values: list[str]) -> None:
    extras = [f"X-CUSTOM-{n};X-P=1:{_vcard.escape(v)}" for n, v in enumerate(values)]
    payload = canonicalize(
        "contact", {"uid": "u", "provider_data": {"vcard": {"properties": extras}}}
    )
    lines = next(_vcard.cards(_vcard.build_vcard(payload)))
    assert (
        _vcard.contact_payload(lines, _vcard.Losses())["provider_data"] == payload["provider_data"]
    )


# --- Migrations --------------------------------------------------------------------------------


def test_migrate_every_export_into_a_new_directory(tmp_path: Path) -> None:
    result = migrate(
        VcardConnector({"path": str(FIXTURES)}),
        VcardConnector({"path": str(tmp_path / "new")}),
        bundle_path=tmp_path / "b.usmp",
    )

    assert result.report is not None and result.report.ok, result.report
    assert result.report.summary.total == 10
    with BundleReader(tmp_path / "b.usmp") as bundle:
        assert len(bundle.raw_names) == 6


def test_synthetic_address_book_migrates_without_loss(tmp_path: Path) -> None:
    items = contacts_items(1000)
    result = migrate(
        MemoryConnector({"domain": "contacts"}, items=items),
        VcardConnector({"path": str(tmp_path / "out")}),
        bundle_path=tmp_path / "b.usmp",
    )

    assert result.report is not None and result.report.ok
    summary = result.report.summary
    assert (summary.total, summary.verified, summary.verified_with_declared_loss) == (1001, 1001, 0)

    again = migrate(
        VcardConnector({"path": str(tmp_path / "out" / "USMP test contacts.vcf")}),
        VcardConnector({"path": str(tmp_path / "copy")}),
        bundle_path=tmp_path / "c.usmp",
    )
    assert again.report is not None and again.report.summary.verified == 1001


def test_description_cannot_be_stored_and_is_declared(tmp_path: Path) -> None:
    book = address_book_item("s", "b", {"name": "Friends", "description": "Close ones"})
    result = migrate(
        MemoryConnector({"domain": "contacts"}, items=[book]),
        VcardConnector({"path": str(tmp_path / "out")}),
        bundle_path=tmp_path / "b.usmp",
    )
    assert result.report is not None and result.report.ok
    [verdict] = result.report.items
    assert verdict.status is ItemStatus.VERIFIED_WITH_DECLARED_LOSS
    assert verdict.declared_loss_fields == ["description"]
    assert result.report.losses[0].reason is LossReason.UNSUPPORTED_BY_TARGET


def test_synthetic_main_writes_a_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "t.vcf"
    synthetic_main([str(path), "--contacts", "60"])
    assert "Wrote 60 contacts" in capsys.readouterr().out
    assert len(contacts(read(path))) == 60
    with pytest.raises(SystemExit):
        synthetic_main([str(path)])


def _cli(*args: str) -> Any:
    return CliRunner().invoke(app, ["migrate", *args, "--yes"])


def test_cli_vcard_to_jsondir_and_back(tmp_path: Path) -> None:
    common = ["--report-dir", str(tmp_path / "r")]
    first = _cli("--from", f"vcard:path={FIXTURES}", "--to", f"jsondir:path={tmp_path / 'j'}",
                 "--domain", "contacts", "--bundle", str(tmp_path / "a.usmp"), *common)  # fmt: skip
    assert first.exit_code == 0, first.output
    assert "Migration preview: contacts" in first.output
    assert "Migration verified" in first.output

    back = _cli("--from", f"jsondir:path={tmp_path / 'j'}", "--to", f"vcard:path={tmp_path / 'v'}",
                "--domain", "contacts", "--bundle", str(tmp_path / "b.usmp"), *common)  # fmt: skip
    assert back.exit_code == 0, back.output
    assert sorted(p.name for p in (tmp_path / "v").iterdir()) == [
        "apple.vcf", "google.vcf", "outlook.vcf", "v4.vcf"
    ]  # fmt: skip


def test_cli_moves_only_the_named_address_book(tmp_path: Path) -> None:
    result = _cli("--from", f"vcard:path={FIXTURES}", "--to", f"vcard:path={tmp_path / 'v'}",
                  "--calendar", "Google", "--bundle", str(tmp_path / "a.usmp"),
                  "--report-dir", str(tmp_path / "r"))  # fmt: skip
    assert result.exit_code == 0, result.output
    assert [p.name for p in (tmp_path / "v").iterdir()] == ["google.vcf"]


def test_cli_refuses_dates_for_contacts(tmp_path: Path) -> None:
    result = _cli("--from", f"vcard:path={FIXTURES}", "--to", f"vcard:path={tmp_path / 'v'}",
                  "--since", "2026-01-01", "--bundle", str(tmp_path / "a.usmp"),
                  "--report-dir", str(tmp_path / "r"))  # fmt: skip
    assert result.exit_code != 0
    assert "contacts have no dates" in result.output
    assert not (tmp_path / "v").exists()


# --- Undo --------------------------------------------------------------------------------------


def _migrated(tmp_path: Path, count: int = 5) -> tuple[Path, Path]:
    target = tmp_path / "out"
    bundle = tmp_path / "a.usmp"
    source = MemoryConnector({"domain": "contacts"}, items=contacts_items(count))
    result = migrate(source, VcardConnector({"path": str(target)}), bundle_path=bundle)
    assert result.report is not None and result.report.ok
    return target, bundle


def test_undo_removes_the_cards_and_the_file_it_wrote(tmp_path: Path) -> None:
    from usmp.core.undo import undo

    target, bundle = _migrated(tmp_path)

    result = undo(VcardConnector({"path": str(target)}), bundle_path=bundle)

    assert result.report is not None
    assert {i.outcome.value for i in result.report.items} == {"removed"}
    assert list(target.glob("*.vcf")) == []


def test_undo_keeps_cards_added_or_changed_since(tmp_path: Path) -> None:
    from usmp.core.undo import undo

    target, bundle = _migrated(tmp_path)
    [path] = target.glob("*.vcf")
    text = path.read_bytes().decode()
    first = text.index("END:VCARD\r\n") + len("END:VCARD\r\n")
    # The user changes the first card's name and adds a card of their own.
    edited = text[:first].replace("FN:", "FN:Changed ", 1) + text[first:]
    mine = "BEGIN:VCARD\r\nVERSION:3.0\r\nUID:mine\r\nFN:Mine\r\nEND:VCARD\r\n"
    path.write_bytes((edited + mine).encode())

    result = undo(VcardConnector({"path": str(target)}), bundle_path=bundle)

    assert result.report is not None
    outcomes = [i.outcome.value for i in result.report.items]
    assert outcomes.count("removed") == 4
    assert outcomes.count("kept") == 2  # the changed card, and the file that still holds cards
    left = [r.item.payload["uid"] for r in read(path) if r.item.type == "contact"]
    assert len(left) == 2 and "mine" in left


def test_remove_checks_the_mark_and_that_the_file_is_unchanged(tmp_path: Path) -> None:
    from usmp.sdk.connector import Removal

    target, _ = _migrated(tmp_path, 2)
    [path] = target.glob("*.vcf")
    writer = VcardConnector({"path": str(target)}).open_writer()
    contact = next(r.item for r in read(path) if r.item.type == "contact")
    native = contact.source.native_id
    wrong = Removal("usmp:00000000-0000-0000-0000-000000000000", native, "contact")
    gone = Removal(wrong.usmp_id, f"{path.name}#nobody", "contact")
    not_ours = Removal(wrong.usmp_id, path.name, "address_book", created=False)

    outcomes = list(writer.remove("contacts", [wrong, gone, not_ours]))

    assert [(o.outcome.value, o.reason) for o in outcomes] == [
        ("kept", "it no longer carries USMP's mark"),
        ("already_gone", None),
        ("kept", "it still holds contacts"),
    ]
    other_domain = list(writer.remove("calendar", [wrong]))

    assert other_domain == []
