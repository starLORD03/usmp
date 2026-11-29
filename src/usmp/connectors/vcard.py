"""vCard files (``.vcf``), as exported by Apple Contacts, Google Contacts, Outlook and others.

``path`` is either one ``.vcf`` file (one address book) or a directory of ``.vcf`` files (one
address book per file, named after the file). Every card becomes a ``contact`` item. Cards are
read in vCard 2.1, 3.0 or 4.0 and written as vCard 3.0, which every contacts app imports.

Properties the contacts model has no field for are kept in ``provider_data`` and written back as
they were, and the original card is kept in the bundle. See ``spec/domains/contacts.md``.
"""

import os
import re
import tempfile
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar

from pydantic import ValidationError

from usmp.connectors._vcard import (
    USMP_BOOK_ID,
    USMP_ID,
    Line,
    Losses,
    build_vcard,
    cards,
    contact_payload,
    contacts_capabilities,
    generated_uid,
    marker,
    raw_name,
    unstorable_fields,
)
from usmp.core.models import CapabilityManifest, Item, LossReason, LossRecord, Severity
from usmp.domains.contacts import address_book_item, contact_item
from usmp.sdk.connector import (
    Connector,
    ConnectorError,
    ExportRecord,
    Reader,
    Writer,
    WriteResult,
)

NAME = "vcard"
DOMAIN = "contacts"
DEFAULT_BOOK = "Contacts"
_UNSAFE_NAME = re.compile(r'[\\/:*?"<>|#\x00-\x1f]')


def _parse(path: Path) -> list[list[Line]]:
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise ConnectorError(f"cannot read {path}: {exc}") from exc
    return list(cards(data))


def _native_ids(
    path: Path, found: list[list[Line]]
) -> Iterator[tuple[str, list[Line], str | None]]:
    """``(native id, lines, generated UID or None)`` per card; repeated UIDs get ``#2``, ``#3``…"""
    seen: dict[str, int] = {}
    for lines in found:
        uid = next((ln.value.strip() for ln in lines if ln.name == "UID" and ln.value.strip()), "")
        generated = not uid
        uid = uid or generated_uid(lines)
        seen[uid] = seen.get(uid, 0) + 1
        suffix = f"#{seen[uid]}" if seen[uid] > 1 else ""
        yield f"{path.name}#{uid}{suffix}", lines, uid if generated else None


def _read_file(path: Path) -> Iterator[ExportRecord]:
    book = address_book_item(NAME, path.name, {"name": path.stem or DEFAULT_BOOK})
    yield ExportRecord(item=book)
    for native_id, lines, generated in _native_ids(path, _parse(path)):
        losses = Losses()
        payload = contact_payload(lines, losses)
        if generated:
            payload["uid"] = generated
            losses.lose("uid", "card had no UID; one was generated from its contents")
        try:
            item = contact_item(NAME, native_id, payload, parent=book.usmp_id)
        except ValidationError as exc:
            first = exc.errors()[0]
            raise ConnectorError(
                f"{path}: card {payload.get('uid')} cannot be represented: "
                f"{'.'.join(map(str, first['loc']))}: {first['msg']}"
            ) from exc
        records = [
            LossRecord(
                usmp_id=item.usmp_id,
                field=f,
                reason=r,
                severity=Severity.INFO if f == "uid" else Severity.WARNING,
                stage="export",
                detail=d,
            )
            for f, r, d in losses.items
        ]
        text = "BEGIN:VCARD\r\n" + "".join(ln.text + "\r\n" for ln in lines) + "END:VCARD\r\n"
        yield ExportRecord(
            item=item, losses=records, raw=text.encode(), raw_name=raw_name(native_id)
        )


def _files(path: Path) -> list[Path]:
    if path.is_file():
        return [path]
    if path.is_dir():
        return sorted(p for p in path.iterdir() if p.suffix.lower() == ".vcf" and p.is_file())
    raise ConnectorError(f"{path} does not exist")


class _VcardReader(Reader):
    def __init__(self, path: Path) -> None:
        self._path = path

    def read(self, domain: str) -> Iterator[ExportRecord]:
        if domain != DOMAIN:
            return
        for file in _files(self._path):
            yield from _read_file(file)


def _file_name(name: str) -> str:
    """``name`` as a file name, exactly when it is safe to use as one."""
    if _UNSAFE_NAME.search(name) or name.startswith(".") or name != name.strip():
        slug = re.sub(r"[^\w.-]+", "-", name, flags=re.UNICODE).strip("-.")
        return slug or "contacts"
    return name


def _book_file(base: Path, name: str, taken: set[Path]) -> Path:
    """The file a new address book called ``name`` goes into: ``Name.vcf``, ``Name (2).vcf``…"""
    stem, n = _file_name(name), 1
    target = base / f"{stem}.vcf"
    while target in taken or target.exists():
        n += 1
        target = base / f"{stem} ({n}).vcf"
    return target


def _markers(paths: Iterable[Path]) -> tuple[dict[str, Path], dict[str, str]]:
    """Address books (``usmp_id`` -> file) and contacts (``usmp_id`` -> native id) already there."""
    books: dict[str, Path] = {}
    contacts: dict[str, str] = {}
    for path in paths:
        for native_id, lines, _ in _native_ids(path, _parse(path)):
            if book_id := marker(lines, USMP_BOOK_ID):
                books.setdefault(book_id, path)
            if contact_id := marker(lines, USMP_ID):
                contacts[contact_id] = native_id
    return books, contacts


def _contact_losses(item: Item) -> tuple[LossRecord, ...]:
    return tuple(
        LossRecord(usmp_id=item.usmp_id, field=f, reason=LossReason.VALUE_CONVERTED,
                   stage="import", detail="vCard cannot store this value exactly")
        for f in unstorable_fields(item.payload)
    )  # fmt: skip


def _book_losses(item: Item, path: Path) -> tuple[LossRecord, ...]:
    if path.stem == item.payload["name"]:
        return ()
    return (
        LossRecord(usmp_id=item.usmp_id, field="name", reason=LossReason.VALUE_CONVERTED,
                   severity=Severity.INFO, stage="import", detail=f"stored as {path.name!r}"),
    )  # fmt: skip


@dataclass
class _PendingFile:
    path: Path
    usmp_id: str | None = None
    cards: list[str] = field(default_factory=list)


class _VcardWriter(Writer):
    def __init__(self, path: Path) -> None:
        self._path = path
        self.single = path.suffix.lower() == ".vcf"
        self._present: dict[str, Path] = {}  # address books an earlier run wrote

    def _target(self, name: str, taken: set[Path]) -> Path:
        if self.single:
            if taken:
                raise ConnectorError(
                    f"{self._path} is a single file but the data has several address books; "
                    "give a directory instead"
                )
            target = self._path
        else:
            target = _book_file(self._path, name, taken)
        if target.exists():
            raise ConnectorError(f"refusing to overwrite existing file {target}")
        return target

    def existing_files(self) -> list[Path]:
        if self.single:
            return [self._path] if self._path.is_file() else []
        if not self._path.is_dir():
            return []
        return sorted(p for p in self._path.iterdir() if p.suffix.lower() == ".vcf" and p.is_file())

    def already_written(
        self, items: Sequence[Item], known: Mapping[str, WriteResult]
    ) -> Iterator[WriteResult]:
        # Files are written whole at the end, so the files themselves are the only truth.
        books, contacts = _markers(self.existing_files())
        for item in items:
            if item.type == "address_book" and item.usmp_id in books:
                self._present[item.usmp_id] = books[item.usmp_id]
                path = books[item.usmp_id]
                yield WriteResult(item.usmp_id, path.name, _book_losses(item, path))
            elif item.type == "contact" and item.usmp_id in contacts:
                yield WriteResult(item.usmp_id, contacts[item.usmp_id], _contact_losses(item))

    def write(self, items: Iterable[Item]) -> Iterator[WriteResult]:
        files: dict[str, _PendingFile] = {}  # address book usmp_id -> file
        results: list[WriteResult] = []
        uids: dict[Path, dict[str, int]] = {}
        for item in items:
            if item.domain != DOMAIN or item.type not in ("address_book", "contact"):
                raise ConnectorError(f"cannot write {item.domain}/{item.type} items to vCard")
            if item.type == "address_book":
                path = self._target(str(item.payload["name"]), {f.path for f in files.values()})
                files[item.usmp_id] = _PendingFile(path, item.usmp_id)
                results.append(WriteResult(item.usmp_id, path.name, _book_losses(item, path)))
                continue
            if item.parent in self._present:
                raise ConnectorError(
                    f"{self._present[item.parent]} already holds this address book from an "
                    f"earlier run; refusing to overwrite it to add contact {item.payload['uid']}"
                )
            key = item.parent if item.parent in files else "__default__"
            if key not in files:
                path = self._target(DEFAULT_BOOK, {f.path for f in files.values()})
                files[key] = _PendingFile(path)
            pending = files[key]
            markers = {USMP_ID: item.usmp_id}
            if pending.usmp_id:
                markers[USMP_BOOK_ID] = pending.usmp_id
            pending.cards.append(build_vcard(item.payload, markers))
            count = uids.setdefault(pending.path, {})
            uid = str(item.payload["uid"])
            count[uid] = count.get(uid, 0) + 1
            suffix = f"#{count[uid]}" if count[uid] > 1 else ""
            native_id = f"{pending.path.name}#{uid}{suffix}"
            results.append(WriteResult(item.usmp_id, native_id, _contact_losses(item)))
        if not self.single:
            self._path.mkdir(parents=True, exist_ok=True)
        for pending in files.values():
            _write_file(pending)
        # Only report items once their file is safely on disk.
        yield from results

    def read_back(self, domain: str, native_ids: Sequence[str]) -> Iterator[Item]:
        wanted = set(native_ids)
        files = {n.split("#", 1)[0] for n in wanted}
        base = self._path.parent if self.single else self._path
        for name in sorted(files):
            path = base / name
            if path.is_file():
                for record in _read_file(path):
                    if record.item.source.native_id in wanted:
                        yield record.item


def _write_file(pending: _PendingFile) -> None:
    pending.path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=pending.path.parent, prefix=".tmp-", suffix=".vcf")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write("".join(pending.cards).encode())
        if pending.path.exists():
            raise ConnectorError(f"refusing to overwrite existing file {pending.path}")
        Path(tmp).replace(pending.path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# --- Connector ---------------------------------------------------------------------------------


class VcardConnector(Connector):
    name = NAME
    display_name = "vCard file"
    description = "Contacts as .vcf files: exports from Apple, Google, Outlook, Android."
    config_keys: ClassVar[Mapping[str, str]] = {
        "path": "a .vcf file, or a directory with one .vcf file per address book",
    }

    @property
    def path(self) -> Path:
        return Path(self.require("path")).expanduser()

    def capabilities(self) -> CapabilityManifest:
        return contacts_capabilities(NAME, self.display_name)

    def open_reader(self) -> Reader:
        path = self.path
        if not path.exists():
            raise ConnectorError(f"{self.display_name}: {path} does not exist")
        return _VcardReader(path)

    def expected_losses(self, items: Sequence[Item]) -> Iterator[LossRecord]:
        writer = _VcardWriter(self.path)
        present, _ = _markers(writer.existing_files())
        taken: set[Path] = set()
        for item in items:
            if item.domain != DOMAIN:
                continue
            if item.type == "contact":
                yield from _contact_losses(item)
            elif item.type == "address_book":
                if item.usmp_id in present:
                    target = present[item.usmp_id]
                elif writer.single:
                    target = self.path
                else:
                    target = _book_file(self.path, str(item.payload["name"]), taken)
                taken.add(target)
                yield from _book_losses(item, target)

    def open_writer(self) -> Writer:
        return _VcardWriter(self.path)
