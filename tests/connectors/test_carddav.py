"""The CardDAV connector against a real Radicale server, plus iCloud's quirks on top of it."""

import hashlib
import re
import uuid
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any

import pytest

from usmp.connectors import carddav
from usmp.connectors._ical import NOT_MARKED
from usmp.connectors.carddav import ONE_BOOK, CardDavConnector, _Dav
from usmp.connectors.memory import MemoryConnector
from usmp.connectors.vcard import VcardConnector
from usmp.core.engine import MigrationResult, migrate, resume
from usmp.core.models import Item, UndoOutcome
from usmp.core.progress import read_progress
from usmp.core.undo import undo
from usmp.domains.contacts import address_book_item, contact_item
from usmp.sdk.connector import (
    ConnectorError,
    Removal,
    RemovalOutcome,
    Writer,
    WriteResult,
)
from usmp.testing import ConnectorConformance
from usmp.testing.synthetic_contacts import contacts_items

PASSWORD_ENV = "USMP_TEST_CARDDAV_PASSWORD"  # noqa: S105 - a variable name
CONTACTS = 60


@pytest.fixture(autouse=True)
def _password(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PASSWORD_ENV, "test")


def connector(url: str, user: str, **extra: str) -> CardDavConnector:
    return CardDavConnector({"url": url, "username": user, "password_env": PASSWORD_ENV, **extra})


def new_user() -> str:
    return f"user-{uuid.uuid4().hex[:8]}"


def sample() -> list[Item]:
    book = address_book_item("seed", "b", {"name": "Work", "description": "Colleagues"})
    zoe = {
        "uid": "zoe@x",
        "full_name": "Zoë García",
        "name": {"given": "Zoë", "family": "García"},
        "emails": [{"address": "zoe@example.com", "types": ["work"], "pref": 1}],
        "phones": [{"number": "+1 555 0100", "types": ["cell"]}],
        "addresses": [{"street": "1 Main St\nApt 2", "locality": "Springfield", "types": ["home"]}],
        "birthday": "--03-15",
        "notes": ["Line 1\nLine 2; semi, comma \\ back"],
        "categories": ["Friends"],
    }
    group = {
        "uid": "group@x",
        "kind": "group",
        "full_name": "Book club",
        "members": ["urn:uuid:zoe@x"],
    }
    return [
        book,
        contact_item("seed", "c1", zoe, parent=book.usmp_id),
        contact_item("seed", "c2", group, parent=book.usmp_id),
    ]


def source(count: int = CONTACTS) -> MemoryConnector:
    return MemoryConnector({"domain": "contacts"}, items=contacts_items(count))


def assert_complete(result: MigrationResult, total: int) -> None:
    report = result.report
    assert report is not None
    assert report.summary.total == total
    assert report.summary.mismatch == 0, [i for i in report.items if i.status == "mismatch"][:3]
    assert report.summary.missing == 0, [i for i in report.items if i.status == "missing"][:3]
    assert report.ok, report.errors


def books(target: CardDavConnector) -> list[dict[str, Any]]:
    return [
        dict(r.item.payload)
        for r in target.open_reader().read("contacts")
        if r.item.type == "address_book"
    ]


class TestCardDavConformance(ConnectorConformance):
    finds_written = True
    domain = "contacts"

    @pytest.fixture(autouse=True)
    def _server(self, radicale: tuple[str, Path]) -> None:
        self.url, self.store = radicale
        self.user = new_user()

    def make_connector(self) -> CardDavConnector:
        return connector(self.url, self.user)

    def sample_items(self) -> list[Item]:
        return sample()

    def provider_state(self) -> Any:
        root = self.store
        return {
            str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*")
            if p.is_file() and self.user in str(p) and ".Radicale.cache" not in str(p)
        }


def test_source_client_blocks_every_write_method(radicale: tuple[str, Path]) -> None:
    url, _ = radicale
    reader = connector(url, new_user()).open_reader()

    for method in ["PUT", "DELETE", "MKCOL", "PROPPATCH", "MOVE", "POST"]:
        with pytest.raises(ConnectorError, match=f"blocked a {method} request"):
            reader._dav.request(url, method)  # type: ignore[attr-defined]


def test_vcf_to_carddav_and_back_keeps_every_contact(
    radicale: tuple[str, Path], tmp_path: Path
) -> None:
    url, _ = radicale
    user = new_user()
    items = contacts_items(CONTACTS)
    list(VcardConnector({"path": str(tmp_path / "in")}).open_writer().write(items))

    there = migrate(
        VcardConnector({"path": str(tmp_path / "in")}),
        connector(url, user),
        bundle_path=tmp_path / "a.usmp",
    )
    back = migrate(
        connector(url, user),
        VcardConnector({"path": str(tmp_path / "back")}),
        bundle_path=tmp_path / "b.usmp",
    )

    assert_complete(there, CONTACTS + 1)
    assert_complete(back, CONTACTS + 1)

    def hashes(path: Path) -> dict[str, str]:
        records = VcardConnector({"path": str(path)}).open_reader().read("contacts")
        return {
            str(r.item.payload["uid"]): r.item.content_hash
            for r in records
            if r.item.type == "contact"
        }

    original = hashes(tmp_path / "in")
    assert len(original) == CONTACTS
    assert hashes(tmp_path / "back") == original


def test_rerun_writes_nothing_and_makes_no_second_book(
    radicale: tuple[str, Path], tmp_path: Path
) -> None:
    url, _ = radicale
    user = new_user()
    migrate(source(), connector(url, user), bundle_path=tmp_path / "a.usmp")

    again = migrate(source(), connector(url, user), bundle_path=tmp_path / "b.usmp")

    assert_complete(again, CONTACTS + 1)
    assert again.report is not None and again.report.summary.already_present == CONTACTS + 1
    assert [b["name"] for b in books(connector(url, user))] == ["USMP test contacts"]


def interrupt_after(target: CardDavConnector, limit: int) -> CardDavConnector:
    original = target.open_writer

    def open_writer() -> Writer:
        writer = original()
        write = writer.write

        def limited(items: Iterable[Item]) -> Iterator[WriteResult]:
            for n, result in enumerate(write(items)):
                if n == limit:
                    raise KeyboardInterrupt
                yield result

        writer.write = limited  # type: ignore[method-assign]
        return writer

    target.open_writer = open_writer  # type: ignore[method-assign]
    return target


def test_interrupted_migration_resumes_without_duplicates(
    radicale: tuple[str, Path], tmp_path: Path
) -> None:
    url, _ = radicale
    user = new_user()
    bundle = tmp_path / "b.usmp"
    with pytest.raises(KeyboardInterrupt):
        migrate(
            source(), interrupt_after(connector(url, user, workers="1"), 15), bundle_path=bundle
        )
    record = read_progress(bundle)
    assert record is not None and 0 < len(record[1]) <= 15

    resumed = resume(connector(url, user), bundle_path=bundle)

    assert_complete(resumed, CONTACTS + 1)
    assert [b["name"] for b in books(connector(url, user))] == ["USMP test contacts"]


def test_name_collision_creates_a_new_book_with_a_declared_loss(
    radicale: tuple[str, Path], tmp_path: Path
) -> None:
    url, _ = radicale
    user = new_user()
    list(connector(url, user).open_writer().write([address_book_item("s", "x", {"name": "Work"})]))

    result = migrate(
        MemoryConnector({"domain": "contacts"}, items=sample()),
        connector(url, user),
        bundle_path=tmp_path / "a.usmp",
    )

    assert_complete(result, 3)
    assert result.report is not None
    assert [(x.field, x.detail) for x in result.report.losses] == [("name", "stored as 'Work (2)'")]
    assert sorted(b["name"] for b in books(connector(url, user))) == ["Work", "Work (2)"]


def test_merge_into_an_existing_book_is_previewed_and_declared(
    radicale: tuple[str, Path], tmp_path: Path
) -> None:
    url, _ = radicale
    user = new_user()
    list(connector(url, user).open_writer().write([address_book_item("s", "x", {"name": "Mine"})]))
    target = connector(url, user, addressbook="Mine")
    src = MemoryConnector({"domain": "contacts"}, items=sample())

    preview = migrate(src, target, bundle_path=tmp_path / "a.usmp", dry_run=True).preview
    result = migrate(src, target, bundle_path=tmp_path / "b.usmp")

    shown = sorted((x.field, x.detail) for x in preview.losses)
    assert shown == [
        ("description", "merged into the existing address book 'Mine'"),
        ("name", "stored as 'Mine'"),
    ]
    assert_complete(result, 3)
    assert result.report is not None
    assert sorted((x.field, x.detail) for x in result.report.losses) == shown
    assert [b["name"] for b in books(connector(url, user))] == ["Mine"]


def test_contact_already_in_an_existing_book_is_not_overwritten(
    radicale: tuple[str, Path],
) -> None:
    url, _ = radicale
    user = new_user()
    items = sample()
    list(connector(url, user).open_writer().write([items[0], items[1]]))
    copy = contact_item("other", "c9", dict(items[1].payload))

    with pytest.raises(ConnectorError, match="already exists in the address book 'Work'"):
        list(connector(url, user, addressbook="Work").open_writer().write([copy]))


def test_a_repeated_upload_whose_answer_was_lost_is_recognised(
    radicale: tuple[str, Path],
) -> None:
    url, _ = radicale
    user = new_user()
    items = sample()
    writer = connector(url, user).open_writer()
    [book_result] = list(writer.write([items[0]]))
    book = carddav._Book(book_result.native_id, "Work", marker=items[0].usmp_id)

    first = writer._store((book, items[1]))  # type: ignore[attr-defined]
    again = writer._store((book, items[1]))  # type: ignore[attr-defined]
    other = contact_item("s", "c3", dict(items[1].payload), parent=items[0].usmp_id)

    assert again == first
    with pytest.raises(ConnectorError, match="already exists"):
        writer._store((book, other))  # type: ignore[attr-defined]


def test_undo_removes_only_what_the_migration_created(
    radicale: tuple[str, Path], tmp_path: Path
) -> None:
    url, _ = radicale
    user = new_user()
    bundle = tmp_path / "a.usmp"
    first = migrate(MemoryConnector({"domain": "contacts"}, items=sample()), connector(url, user),
                    bundle_path=bundle)  # fmt: skip
    assert_complete(first, 3)
    # The user adds a contact to the new address book, and edits one USMP wrote.
    writer = connector(url, user).open_writer()
    record = read_progress(bundle)
    assert record is not None
    book_url = record[1][sample()[0].usmp_id].native_id
    mine = "BEGIN:VCARD\r\nVERSION:3.0\r\nUID:mine@x\r\nFN:Added by me\r\nEND:VCARD\r\n"
    put = writer._dav.request(  # type: ignore[attr-defined]
        book_url + "mine.vcf", "PUT", mine, {"Content-Type": "text/vcard"}
    )
    assert put.status < 300

    result = undo(connector(url, user), bundle_path=bundle)

    assert result.report is not None
    outcomes = {i.usmp_id: (i.outcome, i.reason) for i in result.report.items}
    book, zoe, group = sample()
    assert outcomes[zoe.usmp_id][0] is UndoOutcome.REMOVED
    assert outcomes[group.usmp_id][0] is UndoOutcome.REMOVED
    assert outcomes[book.usmp_id] == (UndoOutcome.KEPT, carddav.NOT_EMPTY)
    left = [
        r.item.payload["uid"]
        for r in connector(url, user).open_reader().read("contacts")
        if r.item.type == "contact"
    ]
    assert left == ["mine@x"]


def test_undo_keeps_a_card_that_lost_its_mark_and_removes_an_empty_book(
    radicale: tuple[str, Path], tmp_path: Path
) -> None:
    url, _ = radicale
    user = new_user()
    bundle = tmp_path / "a.usmp"
    migrate(MemoryConnector({"domain": "contacts"}, items=sample()), connector(url, user),
            bundle_path=bundle)  # fmt: skip
    writer = connector(url, user).open_writer()
    record = read_progress(bundle)
    assert record is not None
    book, zoe, group = (
        Removal(i.usmp_id, record[1][i.usmp_id].native_id, i.type, record[1][i.usmp_id].created)
        for i in sample()
    )
    stranger = Removal(sample()[1].usmp_id[:-4] + "0000", zoe.native_id, "contact")

    kept = list(writer.remove("contacts", [stranger]))
    gone = list(writer.remove("contacts", [zoe, group, book]))
    again = list(writer.remove("contacts", [zoe, book]))

    assert [(r.outcome, r.reason) for r in kept] == [(RemovalOutcome.KEPT, NOT_MARKED)]
    assert [r.outcome for r in gone] == [RemovalOutcome.REMOVED] * 3
    assert [r.outcome for r in again] == [RemovalOutcome.ALREADY_GONE] * 2


def test_nextcloud_system_address_book_is_not_read(radicale: tuple[str, Path]) -> None:
    url, _ = radicale
    user = new_user()
    writer = connector(url, user).open_writer()
    list(writer.write(sample()[:1]))
    dav: _Dav = writer._dav  # type: ignore[attr-defined]
    body = (
        '<?xml version="1.0"?><d:mkcol xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:carddav">'
        "<d:set><d:prop><d:resourcetype><d:collection/><c:addressbook/></d:resourcetype>"
        "</d:prop></d:set></d:mkcol>"
    )
    made = dav.request(dav.home() + "z-server-generated--system/", "MKCOL", body, carddav._XML)
    assert made.status < 300

    assert [b["name"] for b in books(connector(url, user))] == ["Work"]


def test_reading_an_address_book_that_does_not_exist_names_the_others(
    radicale: tuple[str, Path],
) -> None:
    url, _ = radicale
    user = new_user()
    list(connector(url, user).open_writer().write(sample()[:1]))

    with pytest.raises(ConnectorError, match="no address book named 'Nope'; available: Work"):
        list(connector(url, user, addressbook="Nope").open_reader().read("contacts"))


# --- iCloud: one address book, and it cannot make another ----------------------------------------


@pytest.fixture
def one_book_server(monkeypatch: pytest.MonkeyPatch) -> Callable[[str, str], None]:
    """Make Radicale behave like iCloud: refuse MKCOL once the account has its address book."""

    def install(url: str, user: str) -> None:
        list(
            connector(url, user)
            .open_writer()
            .write([address_book_item("s", "x", {"name": "card"})])
        )
        original = _Dav.request

        def request(self: _Dav, url: str, method: str, *args: Any, **kwargs: Any) -> Any:
            if method == "MKCOL":
                return type(
                    "Refused", (), {"status": 403, "headers": {}, "raw": "", "tree": None}
                )()
            return original(self, url, method, *args, **kwargs)

        monkeypatch.setattr(_Dav, "request", request)

    return install


def test_one_book_server_gets_everything_merged_and_declared(
    radicale: tuple[str, Path], tmp_path: Path, one_book_server: Callable[[str, str], None]
) -> None:
    url, _ = radicale
    user = new_user()
    one_book_server(url, user)

    result = migrate(source(), connector(url, user), bundle_path=tmp_path / "a.usmp")
    again = migrate(source(), connector(url, user), bundle_path=tmp_path / "b.usmp")

    assert_complete(result, CONTACTS + 1)
    assert result.report is not None
    assert [(x.field, x.detail) for x in result.report.losses] == [("name", ONE_BOOK)]
    assert [b["name"] for b in books(connector(url, user))] == ["card"]
    # Every contact is recognised; the address book is merged into the only one again.
    assert_complete(again, CONTACTS + 1)
    assert again.report is not None and again.report.summary.already_present == CONTACTS
    assert [b["name"] for b in books(connector(url, user))] == ["card"]


def test_icloud_preview_says_everything_goes_into_its_one_address_book() -> None:
    target = connector("https://contacts.icloud.com", "me@icloud.com")
    book = address_book_item("s", "b", {"name": "Work", "description": "Team"})

    losses = list(target.expected_losses([book]))

    assert [(x.field, x.detail) for x in losses] == [("name", ONE_BOOK), ("description", ONE_BOOK)]
    assert list(connector("https://dav.example", "me").expected_losses([book])) == []


def test_icloud_style_group_cards_round_trip(radicale: tuple[str, Path], tmp_path: Path) -> None:
    url, _ = radicale
    user = new_user()
    group = (
        "BEGIN:VCARD\r\nVERSION:3.0\r\nUID:g1\r\nN:Family;;;;\r\nFN:Family\r\n"
        "X-ADDRESSBOOKSERVER-KIND:group\r\n"
        "X-ADDRESSBOOKSERVER-MEMBER:urn:uuid:p1\r\nX-ADDRESSBOOKSERVER-MEMBER:urn:uuid:p2\r\n"
        "END:VCARD\r\n"
    )
    (tmp_path / "Family.vcf").write_text(group)

    there = migrate(VcardConnector({"path": str(tmp_path / "Family.vcf")}), connector(url, user),
                    bundle_path=tmp_path / "a.usmp")  # fmt: skip

    assert_complete(there, 2)
    [contact] = [
        r.item.payload
        for r in connector(url, user).open_reader().read("contacts")
        if r.item.type == "contact"
    ]
    assert contact["kind"] == "group"
    assert contact["members"] == ["urn:uuid:p1", "urn:uuid:p2"]


# --- Configuration ---------------------------------------------------------------------------


def test_plain_http_is_refused_for_servers_elsewhere() -> None:
    with pytest.raises(ConnectorError, match="unencrypted over http://"):
        connector("http://dav.example/", "me").open_writer()


def test_missing_password_says_how_to_store_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(PASSWORD_ENV)
    monkeypatch.setattr("usmp.sdk.credentials.get_secret", lambda *a, **k: None)

    with pytest.raises(
        ConnectorError, match=re.escape("usmp auth set carddav me@https://dav.example")
    ):
        connector("https://dav.example", "me").open_reader()
