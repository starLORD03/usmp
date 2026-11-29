"""CardDAV address books: iCloud, Nextcloud, Fastmail, Radicale and other CardDAV servers.

Configuration::

    carddav:url=https://contacts.icloud.com,username=me@icloud.com

The password is never given on the command line. It is read from the environment variable named
by ``password_env``, or from the OS keychain (store it with
``usmp auth set carddav <username>@<url>``). For iCloud, use an app-specific password.

The address books are found from ``url`` through the account's principal (RFC 6352 §7.1), so the
server's base address is enough. As a source, every request that could change data is refused.
As a target, the connector creates new address books (or uses the one named by ``addressbook``)
and never overwrites existing contacts. Servers that allow only one address book (iCloud) get
everything merged into it, declared before migrating.

Cards are written as vCard 3.0 (``usmp.connectors._vcard``), which iCloud requires.
"""

import hashlib
import uuid
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, ClassVar
from urllib.parse import unquote, urljoin, urlparse
from xml.sax.saxutils import escape as xml_escape

from caldav.davclient import DAVClient

from usmp.connectors._ical import NOT_MARKED
from usmp.connectors._vcard import (
    USMP_BOOK_ID,
    USMP_ID,
    Line,
    build_vcard,
    card_uid,
    cards,
    contact_losses,
    contact_record,
    contacts_capabilities,
    generated_uid,
    marker,
)
from usmp.connectors.caldav import (
    CalDavConnector,
    _errors,
    _ReadOnlyClient,
    _RetryingClient,
    store_parallel,
)
from usmp.core.models import CapabilityManifest, Item, LossReason, LossRecord, Severity
from usmp.domains.contacts import address_book_item
from usmp.sdk.connector import (
    ConnectorError,
    ExportRecord,
    Reader,
    Removal,
    RemovalOutcome,
    RemovalResult,
    Writer,
    WriteResult,
)

NAME = "carddav"
DOMAIN = "contacts"
DEFAULT_BOOK = "Contacts"
NOT_EMPTY = "it still holds contacts"
_MULTIGET_BATCH = 100  # cards fetched per addressbook-multiget request
_DAV = "DAV:"
_CARD = "urn:ietf:params:xml:ns:carddav"
_USMP = "https://github.com/starLORD03/usmp"
_NS = f'xmlns:d="{_DAV}" xmlns:c="{_CARD}" xmlns:u="{_USMP}"'
_XML = {"Content-Type": 'application/xml; charset="utf-8"'}
_VCARD = {"Content-Type": "text/vcard; charset=utf-8"}
# Address books a server makes itself and no user owns (Nextcloud's list of all its users).
_GENERATED = ("z-server-generated--",)
_ONE_BOOK_HOSTS = ("icloud.com",)


class _Client(_RetryingClient):
    protocol = "CardDAV"


class _ReadOnly(_ReadOnlyClient):
    protocol = "CardDAV"


@dataclass(frozen=True)
class _Book:
    url: str
    name: str
    description: str | None = None
    marker: str | None = None

    @property
    def payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"name": self.name}
        if self.description:
            payload["description"] = self.description
        return payload


@dataclass(frozen=True)
class _Card:
    url: str
    etag: str | None
    lines: list[Line]


def _text(element: Any) -> str:
    return "".join(element.itertext()).strip() if element is not None else ""


def _tag(ns: str, name: str) -> str:
    return f"{{{ns}}}{name}"


def _one_book_server(url: str) -> bool:
    host = urlparse(url).hostname or ""
    return any(host == h or host.endswith("." + h) for h in _ONE_BOOK_HOSTS)


class _Dav:
    """The few WebDAV requests CardDAV needs, on top of a (retrying) DAV client."""

    def __init__(self, client: DAVClient, url: str) -> None:
        self.client: Any = client  # the caldav library is only partly typed
        self.url = url
        self._home: str | None = None

    def request(
        self, url: str, method: str, body: str = "", headers: Mapping[str, str] | None = None
    ) -> Any:
        return self.client.request(url, method, body, dict(headers or {}))

    def multistatus(
        self, url: str, method: str, body: str, depth: int | None = None
    ) -> list[tuple[str, dict[str, Any]]]:
        """``(absolute href, {property tag: element})`` per response, from 200 propstats only."""
        headers = dict(_XML)
        if depth is not None:
            headers["Depth"] = str(depth)
        response = self.request(url, method, body, headers)
        if response.status == 404:
            return []
        if response.status != 207:
            raise ConnectorError(f"the server refused {method} {url} (HTTP {response.status})")
        tree = response.tree
        found = []
        for resp in tree.iter(_tag(_DAV, "response")) if tree is not None else ():
            href = urljoin(url, _text(resp.find(_tag(_DAV, "href"))))
            props: dict[str, Any] = {}
            for propstat in resp.iter(_tag(_DAV, "propstat")):
                if " 200 " not in f" {_text(propstat.find(_tag(_DAV, 'status')))} ":
                    continue
                prop = propstat.find(_tag(_DAV, "prop"))
                for child in prop if prop is not None else ():
                    props[child.tag] = child
            found.append((href, props))
        return found

    def _href_prop(self, url: str, ns: str, name: str) -> str | None:
        body = f'<?xml version="1.0"?><d:propfind {_NS}><d:prop><x:{name} xmlns:x="{ns}"/>'
        body += "</d:prop></d:propfind>"
        for _, props in self.multistatus(url, "PROPFIND", body, 0):
            element = props.get(_tag(ns, name))
            href = element.find(_tag(_DAV, "href")) if element is not None else None
            if href is not None and _text(href):
                return urljoin(url, _text(href))
        return None

    def home(self) -> str:
        """The address-book home of the account (RFC 6352 §7.1.1)."""
        if self._home is None:
            principal = self._href_prop(self.url, _DAV, "current-user-principal") or self.url
            home = self._href_prop(principal, _CARD, "addressbook-home-set") or principal
            self._home = home if home.endswith("/") else home + "/"
        return self._home

    def books(self) -> list[_Book]:
        body = (
            f'<?xml version="1.0"?><d:propfind {_NS}><d:prop><d:resourcetype/><d:displayname/>'
            "<c:addressbook-description/><u:usmp-id/></d:prop></d:propfind>"
        )
        found = []
        for href, props in self.multistatus(self.home(), "PROPFIND", body, 1):
            kind = props.get(_tag(_DAV, "resourcetype"))
            if kind is None or kind.find(_tag(_CARD, "addressbook")) is None:
                continue
            if any(g in href for g in _GENERATED):
                continue
            name = _text(props.get(_tag(_DAV, "displayname"))) or unquote(
                href.rstrip("/").rsplit("/", 1)[-1]
            )
            description = _text(props.get(_tag(_CARD, "addressbook-description"))) or None
            mark = _text(props.get(_tag(_USMP, "usmp-id"))) or None
            found.append(_Book(href, name, description, mark))
        # Servers list collections in no particular order; keep exports deterministic.
        return sorted(found, key=lambda b: b.url)

    def book(self, url: str) -> _Book | None:
        body = (
            f'<?xml version="1.0"?><d:propfind {_NS}><d:prop><d:displayname/>'
            "<c:addressbook-description/><u:usmp-id/></d:prop></d:propfind>"
        )
        for _, props in self.multistatus(url, "PROPFIND", body, 0):
            name = _text(props.get(_tag(_DAV, "displayname"))) or unquote(
                url.rstrip("/").rsplit("/", 1)[-1]
            )
            description = _text(props.get(_tag(_CARD, "addressbook-description"))) or None
            return _Book(url, name, description, _text(props.get(_tag(_USMP, "usmp-id"))) or None)
        return None

    def card_urls(self, book_url: str) -> list[str]:
        body = (
            f'<?xml version="1.0"?><d:propfind {_NS}><d:prop><d:resourcetype/><d:getetag/>'
            "</d:prop></d:propfind>"
        )
        urls = []
        for href, props in self.multistatus(book_url, "PROPFIND", body, 1):
            kind = props.get(_tag(_DAV, "resourcetype"))
            if href.rstrip("/") == book_url.rstrip("/"):
                continue
            if kind is not None and kind.find(_tag(_DAV, "collection")) is not None:
                continue
            urls.append(href)
        return sorted(urls)

    def cards(self, book_url: str, urls: Sequence[str] | None = None) -> Iterator[_Card]:
        """The cards at ``urls`` (default: every card) of the address book at ``book_url``.

        Cards the server no longer has are skipped. Each card's URL is given as it was asked for,
        even when the server answers with a differently escaped one (``a%40b.vcf`` vs ``a@b.vcf``).
        """
        wanted = list(urls) if urls is not None else self.card_urls(book_url)
        for start in range(0, len(wanted), _MULTIGET_BATCH):
            batch = wanted[start : start + _MULTIGET_BATCH]
            asked = {unquote(urlparse(u).path): u for u in batch}
            hrefs = "".join(f"<d:href>{xml_escape(urlparse(u).path)}</d:href>" for u in batch)
            body = (
                f'<?xml version="1.0"?><c:addressbook-multiget {_NS}><d:prop><d:getetag/>'
                f"<c:address-data/></d:prop>{hrefs}</c:addressbook-multiget>"
            )
            for href, props in self.multistatus(book_url, "REPORT", body, 1):
                url = asked.get(unquote(urlparse(href).path))
                data = props.get(_tag(_CARD, "address-data"))
                if url is None or data is None:
                    continue
                for lines in cards(_text(data)):
                    etag = _text(props.get(_tag(_DAV, "getetag"))) or None
                    yield _Card(url, etag, lines)
                    break

    def get(self, url: str) -> tuple[int, _Card | None]:
        response = self.request(url, "GET")
        if response.status >= 400:
            return response.status, None
        found = next(cards(response.raw or ""), None)
        etag = (response.headers or {}).get("ETag")
        return response.status, _Card(url, etag, found) if found is not None else None

    def proppatch(self, url: str, prop: str) -> bool:
        body = (
            f'<?xml version="1.0"?><d:propertyupdate {_NS}><d:set><d:prop>{prop}</d:prop>'
            "</d:set></d:propertyupdate>"
        )
        try:
            answers = self.multistatus(url, "PROPPATCH", body)
        except ConnectorError:
            return False
        return any(props for _, props in answers)

    def close(self) -> None:
        self.client.close()


def _contact_records(dav: _Dav, book: _Book, parent: str) -> Iterator[ExportRecord]:
    for card in dav.cards(book.url):
        uid = card_uid(card.lines)
        yield contact_record(
            NAME,
            card.url,
            card.lines,
            parent=parent,
            where=card.url,
            generated=None if uid else generated_uid(card.lines),
        )


class _CardDavReader(Reader):
    def __init__(self, dav: _Dav, only: str | None) -> None:
        self._dav = dav
        self._only = only

    def read(self, domain: str) -> Iterator[ExportRecord]:
        if domain != DOMAIN:
            return
        with _errors("listing address books", "CardDAV"):
            books = self._dav.books()
        names = [b.name for b in books]
        if self._only and self._only not in names:
            raise ConnectorError(
                f"no address book named {self._only!r}; available: "
                f"{', '.join(sorted(names)) or 'none'}"
            )
        for book in books:
            if self._only and book.name != self._only:
                continue
            item = address_book_item(NAME, book.url, book.payload)
            yield ExportRecord(item=item)
            with _errors(f"reading contacts of {book.name!r}", "CardDAV"):
                records = list(_contact_records(self._dav, book, item.usmp_id))
            yield from records

    def close(self) -> None:
        self._dav.close()


def _loss(item: Item, field: str, detail: str) -> LossRecord:
    return LossRecord(
        usmp_id=item.usmp_id,
        field=field,
        reason=LossReason.VALUE_CONVERTED if field == "name" else LossReason.UNSUPPORTED_BY_TARGET,
        severity=Severity.INFO if field == "name" else Severity.WARNING,
        stage="import",
        detail=detail,
    )


ONE_BOOK = "this server has only one address book, so everything was merged into it"


def _book_losses(item: Item, name: str | None, *, merged: bool) -> list[LossRecord]:
    """What storing address book ``item`` as the address book ``name`` changes.

    ``name`` is ``None`` when the server allows only one address book (see :data:`ONE_BOOK`).
    """
    if name is None:
        return [_loss(item, "name", ONE_BOOK)] + (
            [_loss(item, "description", ONE_BOOK)] if "description" in item.payload else []
        )
    losses = []
    if name != item.payload["name"]:
        losses.append(_loss(item, "name", f"stored as {name!r}"))
    if merged and "description" in item.payload:
        # Merging never changes the existing address book's own settings.
        losses.append(_loss(item, "description", f"merged into the existing address book {name!r}"))
    return losses


def _card_url(book_url: str, uid: str) -> str:
    return urljoin(book_url, hashlib.sha256(uid.encode()).hexdigest()[:32] + ".vcf")


class _CardDavWriter(Writer):
    def __init__(self, dav: _Dav, only: str | None, workers: int = 1) -> None:
        self._dav = dav
        self._only = only
        self._workers = workers
        self._created: set[str] = set()  # URLs of address books this writer made
        self._placed: dict[str, _Book] = {}  # address book usmp_id -> book an earlier run made
        self._single: _Book | None = None  # the only address book, if the server allows one

    # --- what is there ---------------------------------------------------------------------

    def _everything(self) -> tuple[list[_Book], dict[str, _Card], dict[str, _Book]]:
        """Address books, cards by contact ``usmp_id``, and books by address-book marker."""
        books = self._dav.books()
        contacts: dict[str, _Card] = {}
        holding: dict[str, _Book] = {}
        for book in books:
            for card in self._dav.cards(book.url):
                if contact_id := marker(card.lines, USMP_ID):
                    contacts[contact_id] = card
                if book_id := marker(card.lines, USMP_BOOK_ID):
                    holding.setdefault(book_id, book)
        return books, contacts, holding

    def already_written(
        self, items: Sequence[Item], known: Mapping[str, WriteResult]
    ) -> Iterator[WriteResult]:
        with _errors("looking for items an earlier run wrote", "CardDAV"):
            books, contacts, holding = self._everything()
        marked = {b.marker: b for b in books if b.marker}
        by_url = {b.url: b for b in books}
        for item in items:
            if item.type == "address_book" and self._only is None:
                earlier = known.get(item.usmp_id)
                book = (
                    marked.get(item.usmp_id)
                    or (by_url.get(earlier.native_id) if earlier else None)
                    or holding.get(item.usmp_id)
                )
                if book is None:
                    continue
                self._placed[item.usmp_id] = book
                losses = earlier.losses if earlier else _book_losses(item, book.name, merged=False)
                yield WriteResult(item.usmp_id, book.url, tuple(losses))
            elif item.type == "contact" and item.usmp_id in contacts:
                yield WriteResult(item.usmp_id, contacts[item.usmp_id].url, contact_losses(item))

    # --- writing ---------------------------------------------------------------------------

    def _make(self, existing: dict[str, _Book], name: str, usmp_id: str | None) -> _Book | None:
        """Create an address book called ``name`` (or ``name (2)``…); ``None`` if refused."""
        unique, n = name, 1
        while unique in existing:
            n += 1
            unique = f"{name} ({n})"
        url = urljoin(self._dav.home(), uuid.uuid4().hex + "/")
        body = (
            f'<?xml version="1.0"?><d:mkcol {_NS}><d:set><d:prop><d:resourcetype><d:collection/>'
            f"<c:addressbook/></d:resourcetype><d:displayname>{xml_escape(unique)}</d:displayname>"
            "</d:prop></d:set></d:mkcol>"
        )
        with _errors(f"creating address book {unique!r}", "CardDAV"):
            response = self._dav.request(url, "MKCOL", body, _XML)
        if response.status >= 400:
            return None
        book = _Book(url, unique, marker=usmp_id)
        existing[unique] = book
        self._created.add(url)
        if usmp_id:
            # Lets a re-run recognise the address book even while it is empty. Optional: servers
            # that refuse custom properties are still recognised by the cards inside.
            self._dav.proppatch(url, f"<u:usmp-id>{xml_escape(usmp_id)}</u:usmp-id>")
        return book

    def _only_book(self, existing: dict[str, _Book]) -> _Book:
        """The address book of a server that refuses to make another one."""
        if self._single is None:
            if not existing:
                raise ConnectorError("the server has no address book and refused to create one")
            books = sorted(existing.values(), key=lambda b: b.url)
            self._single = next((b for b in books if b.name == DEFAULT_BOOK), books[0])
        return self._single

    def _new_book(self, existing: dict[str, _Book], item: Item) -> tuple[_Book, list[LossRecord]]:
        name = str(item.payload["name"])
        book = None if self._single else self._make(existing, name, item.usmp_id)
        if book is None:
            return self._only_book(existing), _book_losses(item, None, merged=True)
        losses = _book_losses(item, book.name, merged=False)
        if "description" in item.payload:
            prop = (
                "<c:addressbook-description>"
                f"{xml_escape(str(item.payload['description']))}</c:addressbook-description>"
            )
            if not self._dav.proppatch(book.url, prop):
                losses.append(_loss(item, "description", "the server refused it"))
        return book, losses

    def write(self, items: Iterable[Item]) -> Iterator[WriteResult]:
        items = list(items)
        for item in items:
            if item.domain != DOMAIN or item.type not in ("address_book", "contact"):
                raise ConnectorError(f"cannot write {item.domain}/{item.type} items to CardDAV")
        with _errors("listing address books", "CardDAV"):
            existing = {b.name: b for b in self._dav.books()}
        by_source: dict[str, _Book] = dict(self._placed)
        merged: _Book | None = None
        if self._only:
            merged = existing.get(self._only) or self._make(existing, self._only, None)
            if merged is None:
                raise ConnectorError(f"the server refused to create address book {self._only!r}")

        for item in items:
            if item.type != "address_book":
                continue
            if merged is not None:
                book, losses = merged, _book_losses(item, merged.name, merged=True)
            else:
                book, losses = self._new_book(existing, item)
            by_source[item.usmp_id] = book
            created = merged is None and book.url in self._created
            yield WriteResult(item.usmp_id, book.url, tuple(losses), created)

        jobs: list[tuple[_Book, Item]] = []
        for item in items:
            if item.type != "contact":
                continue
            target = by_source.get(item.parent or "") or merged
            if target is None:
                made = None if self._single else self._make(existing, DEFAULT_BOOK, None)
                target = merged = made or self._only_book(existing)
            jobs.append((target, item))
        # Contacts going into address books that were already there must not repeat a UID.
        taken: dict[str, set[str]] = {}
        for book in {b.url: b for b, _ in jobs if b.url not in self._created}.values():
            with _errors(f"reading contacts of {book.name!r}", "CardDAV"):
                taken[book.url] = {card_uid(c.lines) or "" for c in self._dav.cards(book.url)}
        for book, item in jobs:
            if str(item.payload["uid"]) in taken.get(book.url, ()):
                raise ConnectorError(
                    f"contact {item.payload['uid']} already exists in the address book "
                    f"{book.name!r}; not overwriting it"
                )
        yield from store_parallel(jobs, self._store, self._workers, NAME)

    def _store(self, job: tuple[_Book, Item]) -> list[WriteResult]:
        book, item = job
        uid = str(item.payload["uid"])
        markers = {USMP_ID: item.usmp_id}
        if book.marker:
            markers[USMP_BOOK_ID] = book.marker
        url = _card_url(book.url, uid)
        headers = {**_VCARD, "If-None-Match": "*"}
        with _errors(f"saving contact {uid}", "CardDAV"):
            response = self._dav.request(url, "PUT", build_vcard(item.payload, markers), headers)
            if response.status == 412:
                # A retried PUT whose first try was stored but whose answer was lost.
                _, card = self._dav.get(url)
                if card is None or marker(card.lines, USMP_ID) != item.usmp_id:
                    raise ConnectorError(
                        f"contact {uid} already exists in the address book {book.name!r}"
                    )
            elif response.status >= 400:
                raise ConnectorError(f"the server refused contact {uid} (HTTP {response.status})")
        return [WriteResult(item.usmp_id, url, contact_losses(item))]

    # --- undo ------------------------------------------------------------------------------

    def remove(self, domain: str, removals: Sequence[Removal]) -> Iterator[RemovalResult]:
        if domain != DOMAIN:
            return
        for removal in removals:
            if removal.type == "contact":
                with _errors(f"removing contact {removal.native_id}", "CardDAV"):
                    yield self._remove_card(removal)
        for removal in removals:
            if removal.type == "address_book":
                with _errors(f"removing address book {removal.native_id}", "CardDAV"):
                    yield self._remove_book(removal)

    def _remove_card(self, removal: Removal) -> RemovalResult:
        """Delete one card, only while it is unchanged since it was checked."""
        status, card = self._dav.get(removal.native_id)
        if status == 404:
            return RemovalResult(removal.usmp_id, RemovalOutcome.ALREADY_GONE)
        if status >= 400:
            raise ConnectorError(f"the server refused to read the contact (HTTP {status})")
        if card is None or marker(card.lines, USMP_ID) != removal.usmp_id:
            return RemovalResult(removal.usmp_id, RemovalOutcome.KEPT, NOT_MARKED)
        condition = {"If-Match": card.etag} if card.etag else {}
        answer = self._dav.request(removal.native_id, "DELETE", "", condition)
        if answer.status == 404:
            return RemovalResult(removal.usmp_id, RemovalOutcome.ALREADY_GONE)
        if answer.status == 412:
            changed = "it changed on the server while undoing"
            return RemovalResult(removal.usmp_id, RemovalOutcome.KEPT, changed)
        if answer.status >= 400:
            raise ConnectorError(f"the server refused to remove the contact (HTTP {answer.status})")
        return RemovalResult(removal.usmp_id, RemovalOutcome.REMOVED)

    def _remove_book(self, removal: Removal) -> RemovalResult:
        book = self._dav.book(removal.native_id)
        if book is None:
            return RemovalResult(removal.usmp_id, RemovalOutcome.ALREADY_GONE)
        mark = book.marker or ""
        # Servers that refuse the marker property: rely on the record that this run created it.
        if mark != removal.usmp_id and (mark or not removal.created):
            return RemovalResult(removal.usmp_id, RemovalOutcome.KEPT, NOT_MARKED)
        if self._dav.card_urls(book.url):
            return RemovalResult(removal.usmp_id, RemovalOutcome.KEPT, NOT_EMPTY)
        answer = self._dav.request(book.url, "DELETE")
        if answer.status >= 400 and answer.status != 404:
            raise ConnectorError(
                f"the server refused to remove the address book (HTTP {answer.status})"
            )
        return RemovalResult(removal.usmp_id, RemovalOutcome.REMOVED)

    # --- verification ----------------------------------------------------------------------

    def read_back(self, domain: str, native_ids: Sequence[str]) -> Iterator[Item]:
        wanted = set(native_ids)
        by_book: dict[str, dict[str, None]] = defaultdict(dict)
        for native_id in native_ids:
            if native_id.endswith("/"):
                with _errors("reading an address book back", "CardDAV"):
                    book = self._dav.book(native_id)
                if book is not None:
                    yield address_book_item(NAME, native_id, book.payload)
            else:
                by_book[native_id.rsplit("/", 1)[0] + "/"][native_id] = None
        for book_url, urls in by_book.items():
            with _errors("reading contacts back", "CardDAV"):
                book = self._dav.book(book_url)
                if book is None:
                    continue
                parent = address_book_item(NAME, book_url, book.payload)
                found = list(self._dav.cards(book_url, list(urls)))
            for card in found:
                uid = card_uid(card.lines)
                record = contact_record(
                    NAME,
                    card.url,
                    card.lines,
                    parent=parent.usmp_id,
                    where=card.url,
                    generated=None if uid else generated_uid(card.lines),
                )
                if record.item.source.native_id in wanted:
                    yield record.item

    def close(self) -> None:
        self._dav.close()


class CardDavConnector(CalDavConnector):
    name = NAME
    display_name = "CardDAV"
    description = "CardDAV address books: iCloud, Nextcloud, Fastmail, Radicale, and others."
    config_keys: ClassVar[Mapping[str, str]] = {
        "url": "server URL, e.g. https://contacts.icloud.com",
        "username": "account name, usually your email address",
        "addressbook": "only read this address book / write everything into this address book",
        "password_env": "environment variable that holds the password (else the OS keychain)",
        "workers": "contacts uploaded at once (default 4)",
        "allow_http": "yes to use a plain http:// server on your own network (sends the password "
        "unencrypted); http:// to this computer is always allowed",
    }

    def capabilities(self) -> CapabilityManifest:
        return contacts_capabilities(NAME, self.display_name, ("name", "description"))

    def _dav(self, cls: type[DAVClient]) -> _Dav:
        return _Dav(self._client(cls), self.require("url"))

    def open_reader(self) -> Reader:
        return _CardDavReader(self._dav(_ReadOnly), self.config.get("addressbook"))

    def expected_losses(self, items: Sequence[Item]) -> Iterator[LossRecord]:
        only = self.config.get("addressbook")
        one_book = _one_book_server(self.require("url"))
        for item in items:
            if item.domain != DOMAIN:
                continue
            if item.type == "contact":
                yield from contact_losses(item)
            elif item.type == "address_book" and only:
                yield from _book_losses(item, only, merged=True)
            elif item.type == "address_book" and one_book:
                yield from _book_losses(item, None, merged=True)

    def open_writer(self) -> Writer:
        workers = self._workers()
        return _CardDavWriter(self._dav(_Client), self.config.get("addressbook"), workers)


__all__ = ["CardDavConnector"]
