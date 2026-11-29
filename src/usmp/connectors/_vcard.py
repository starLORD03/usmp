"""vCard (RFC 6350 4.0, RFC 2426 3.0 and the older 2.1) to and from the contacts model.

Shared by every connector that stores contacts as vCards. Reading accepts 2.1, 3.0 and 4.0.
Writing produces **vCard 3.0**, the version Apple Contacts, iCloud and Google Contacts all import,
with the common extensions for what 3.0 lacks (``X-ANNIVERSARY``, Apple's group properties).

Properties the model has no field for are not dropped: they are kept, exactly as written, in
``provider_data["vcard"]["properties"]`` and written back as they were. Only parameters the model
cannot hold on a mapped property (``LANGUAGE``, ``PID``, ``ALTID``, …) are declared as losses.
"""

import base64
import binascii
import hashlib
import json
import quopri
import re
import uuid
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from pydantic import ValidationError

from usmp.core.models import (
    CapabilityManifest,
    DomainCapability,
    Item,
    LossReason,
    LossRecord,
    Severity,
    TypeCapability,
)
from usmp.domains.contacts import Contact, contact_item
from usmp.sdk.connector import ConnectorError, ExportRecord

FORMAT = "vcard"
"""Key of this format's entry in ``provider_data``: properties the model has no field for."""
USMP_ID = "X-USMP-ID"
"""Marks a card with the ``usmp_id`` it was written from, so re-runs can recognise it."""
USMP_BOOK_ID = "X-USMP-ADDRESSBOOK-ID"
"""Marks a card with the ``usmp_id`` of the address book it was written into."""
PROVIDER_DATA = "X-USMP-PROVIDER-DATA"
USMP_ID_PATTERN = re.compile(r"^usmp:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_UID_NAMESPACE = uuid.UUID("5b7d0c64-6a51-4a39-9d64-2f6f3c8f0a7e")

# Bookkeeping every writer rewrites; deliberately outside the contacts model (spec §3).
BOOKKEEPING = frozenset({"VERSION", "PRODID", "REV"})
MARKERS = frozenset({USMP_ID, USMP_BOOK_ID})
# Parameters the model holds (or that only describe the encoding of the value).
_KEPT_PARAMS = frozenset(
    {"TYPE", "PREF", "VALUE", "CHARSET", "ENCODING", "X-APPLE-OMIT-YEAR", "X-SERVICE-TYPE"}
)
_ENTRY_PROPS = {"EMAIL": "emails", "TEL": "phones", "ADR": "addresses", "URL": "urls",
                "IMPP": "online_services"}  # fmt: skip
_LABEL = "X-ABLABEL"
_KIND_PROPS = ("KIND", "X-ADDRESSBOOKSERVER-KIND")
_MEMBER_PROPS = ("MEMBER", "X-ADDRESSBOOKSERVER-MEMBER")
_ANNIVERSARY_PROPS = ("ANNIVERSARY", "X-ANNIVERSARY")
_ADR_PARTS = ("po_box", "extended", "street", "locality", "region", "postal_code", "country")
_NAME_PARTS = ("family", "given", "additional", "prefixes", "suffixes")
_DATA_PHOTO = re.compile(r"^data:image/([a-z0-9.+-]+);base64,([A-Za-z0-9+/=]+)$")
_DATE_FORMS = (
    (re.compile(r"^(\d{4})-?(\d{2})-?(\d{2})$"), "{0}-{1}-{2}"),
    (re.compile(r"^--(\d{2})-?(\d{2})$"), "--{0}-{1}"),
)

CONTACTS_FIELDS = sorted(Contact.model_fields)


# --- Content lines -----------------------------------------------------------------------------


@dataclass
class Line:
    """One unfolded content line: ``group.NAME;PARAM=a,b:value``."""

    name: str
    value: str
    params: dict[str, list[str]] = field(default_factory=dict)
    group: str | None = None
    text: str = ""
    """The line exactly as read (unfolded), to keep properties the model has no field for."""

    def param(self, key: str) -> list[str]:
        return self.params.get(key, [])

    @property
    def types(self) -> list[str]:
        return [t.lower() for v in self.param("TYPE") for t in v.split(",") if t.strip()]


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def _unfold(text: str) -> list[str]:
    lines: list[str] = []
    for raw in re.split(r"\r\n|\n|\r", text):
        if raw[:1] in (" ", "\t") and lines:
            lines[-1] += raw[1:]
        elif lines and lines[-1].endswith("=") and _is_quoted_printable(lines[-1]):
            lines[-1] = lines[-1][:-1] + raw  # vCard 2.1 soft line break
        elif raw.strip():
            lines.append(raw)
    return lines


def _is_quoted_printable(line: str) -> bool:
    head = line.split(":", 1)[0].upper()
    return "QUOTED-PRINTABLE" in head


def _split_params(head: str) -> list[str]:
    parts, current, quoted = [], "", False
    for ch in head:
        if ch == '"':
            quoted = not quoted
        if ch == ";" and not quoted:
            parts.append(current)
            current = ""
        else:
            current += ch
    parts.append(current)
    return parts


def _caret_unescape(value: str) -> str:
    """RFC 6868 parameter escaping: ``^n`` newline, ``^'`` double quote, ``^^`` caret."""
    return re.sub(r"\^(.)", lambda m: {"n": "\n", "'": '"', "^": "^"}.get(m[1], m[0]), value)


def parse_line(text: str) -> Line | None:
    """Parse one unfolded content line, or ``None`` if it is not one."""
    quoted, colon = False, -1
    for i, ch in enumerate(text):
        if ch == '"':
            quoted = not quoted
        elif ch == ":" and not quoted:
            colon = i
            break
    if colon <= 0:
        return None
    head, value = text[:colon], text[colon + 1 :]
    name_part, *param_parts = _split_params(head)
    group, _, name = name_part.rpartition(".")
    if not re.fullmatch(r"[A-Za-z0-9-]+", name):
        return None
    params: dict[str, list[str]] = {}
    for part in param_parts:
        key, sep, val = part.partition("=")
        if not sep:  # vCard 2.1: TEL;WORK;VOICE:…
            key, val = "TYPE", part
        values = [_caret_unescape(v.strip().strip('"')) for v in val.split(",")]
        params.setdefault(key.strip().upper(), []).extend(v for v in values if v)
    line = Line(name=name.upper(), value=value, params=params, group=group or None, text=text)
    if "QUOTED-PRINTABLE" in (v.upper() for v in line.param("ENCODING")):
        charset = (line.param("CHARSET") or ["utf-8"])[0]
        try:
            line.value = quopri.decodestring(value.encode("latin-1", "replace")).decode(charset)
        except (LookupError, UnicodeDecodeError):
            line.value = quopri.decodestring(value.encode("latin-1", "replace")).decode("latin-1")
    return line


def cards(data: bytes | str) -> Iterator[list[Line]]:
    """Every top-level ``BEGIN:VCARD`` … ``END:VCARD`` in ``data``, as parsed lines."""
    text = data if isinstance(data, str) else _decode(data)
    depth, current = 0, list[Line]()
    for raw in _unfold(text):
        upper = raw.strip().upper()
        if upper == "BEGIN:VCARD":
            depth += 1
            if depth == 1:
                current = []
                continue
        elif upper == "END:VCARD" and depth:
            depth -= 1
            if depth == 0:
                yield current
                continue
        if depth == 1:
            current.append(parse_line(raw) or Line(name="", value="", text=raw))


# --- Values ------------------------------------------------------------------------------------


def unescape(value: str) -> str:
    return re.sub(r"\\(.)", lambda m: "\n" if m[1] in "nN" else m[1], value, flags=re.DOTALL)


def _split(value: str, sep: str) -> list[str]:
    """Split on ``sep`` where it is not escaped with a backslash; parts stay escaped."""
    parts, current, escaped = [], "", False
    for ch in value:
        if escaped:
            current += "\\" + ch
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == sep:
            parts.append(current)
            current = ""
        else:
            current += ch
    parts.append(current + ("\\" if escaped else ""))
    return parts


def _components(value: str) -> list[str]:
    """Structured value (``N``, ``ADR``, ``ORG``): each part, with its list commas kept."""
    return [",".join(unescape(v) for v in _split(part, ",")) for part in _split(value, ";")]


def _list(value: str) -> list[str]:
    return [unescape(v) for v in _split(value, ",")]


def escape(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\n", "\\n")
        .replace(",", "\\,")
        .replace(";", "\\;")
    )


def _partial_date(line: Line) -> str | None:
    value = line.value.strip()
    for pattern, form in _DATE_FORMS:
        if match := pattern.fullmatch(value):
            result = form.format(*match.groups())
            omit = line.param("X-APPLE-OMIT-YEAR")
            if omit and result[:4] == omit[0]:
                result = "--" + result[5:]
            year = int(result[:4]) if result[:2] != "--" else 2000  # 2000: 29 February is valid
            try:
                date(year, int(result[-5:-3]), int(result[-2:]))
            except ValueError:
                return None
            return result
    return None


# --- Reading -----------------------------------------------------------------------------------


@dataclass
class Losses:
    """Collects what one card loses while being read."""

    items: list[tuple[str, LossReason, str]] = field(default_factory=list)

    def lose(self, name: str, detail: str, reason: LossReason = LossReason.VALUE_CONVERTED) -> None:
        self.items.append((name, reason, detail))


def _entry(line: Line, labels: Mapping[str, str], losses: Losses, target: str) -> dict[str, Any]:
    types = [t for t in line.types if t != "pref" and not (target == "emails" and t == "internet")]
    entry: dict[str, Any] = {"types": types}
    prefs = [p for p in line.param("PREF") if p.isdigit()]
    if "pref" in line.types:
        entry["pref"] = 1
    elif prefs and 1 <= int(prefs[0]) <= 100:
        entry["pref"] = int(prefs[0])
    if line.group and line.group.lower() in labels:
        entry["label"] = labels[line.group.lower()]
    extra = sorted(set(line.params) - _KEPT_PARAMS)
    if extra:
        losses.lose(target, f"{line.name} parameter(s) {', '.join(extra)} not kept")
    return entry


def _photo(line: Line) -> str:
    value = re.sub(r"\s+", "", line.value)
    encoding = [e.lower() for e in line.param("ENCODING")]
    if "b" in encoding or "base64" in encoding:
        kind = (line.types or ["jpeg"])[0].removeprefix("image/")
        return f"data:image/{kind};base64,{value}"
    return line.value.strip()


def contact_payload(lines: Sequence[Line], losses: Losses) -> dict[str, Any]:
    """The contacts-model payload for one card's lines (not yet canonical)."""
    labels = {
        line.group.lower(): unescape(line.value)
        for line in lines
        if line.name == _LABEL and line.group
    }
    entry_groups = {
        line.group.lower() for line in lines if line.name in _ENTRY_PROPS and line.group
    }
    lists = (*_ENTRY_PROPS.values(), "nicknames", "organizations", "titles", "roles", "notes",
             "categories", "related", "members")  # fmt: skip
    payload: dict[str, Any] = {key: [] for key in lists}
    extras: list[str] = []
    provider_data: dict[str, Any] = {}

    def once(key: str, value: Any, line: Line) -> None:
        if key in payload:
            extras.append(line.text)
        else:
            payload[key] = value

    for line in lines:
        name = line.name
        if not name:
            losses.lose("provider_data", "a line that is not a vCard property was skipped")
            continue
        if name in BOOKKEEPING or name in MARKERS:
            continue
        if name == _LABEL and line.group and line.group.lower() in entry_groups:
            continue
        if name == PROVIDER_DATA:
            try:
                data = json.loads(base64.b64decode(line.value, validate=True))
                if not isinstance(data, dict):
                    raise ValueError("not an object")
                provider_data.update(data)
            except (ValueError, binascii.Error):
                losses.lose("provider_data", f"{PROVIDER_DATA} is damaged and was skipped")
            continue
        if name in _ENTRY_PROPS and line.value.strip(";, "):
            target = _ENTRY_PROPS[name]
            entry = _entry(line, labels, losses, target)
            if name == "ADR":
                parts = _components(line.value) + [""] * 7
                entry.update(zip(_ADR_PARTS, parts[:7], strict=True))
                if any(p.strip() for p in parts[7:]):
                    losses.lose("addresses", "address has more parts than vCard defines")
            elif name == "TEL":
                number = unescape(line.value).strip()
                entry["number"] = number[4:] if number.lower().startswith("tel:") else number
            elif name == "EMAIL":
                entry["address"] = unescape(line.value)
            else:
                entry["uri"] = unescape(line.value).strip()  # Apple writes http\://
                if line.param("X-SERVICE-TYPE"):
                    entry["service"] = line.param("X-SERVICE-TYPE")[0]
            payload[target].append(entry)
        elif name in _ENTRY_PROPS:
            continue  # an empty email, phone, address or link holds nothing
        elif name == "UID":
            once("uid", line.value.strip(), line)
        elif name == "FN":
            once("full_name", unescape(line.value), line)
        elif name == "N":
            parts = _components(line.value) + [""] * 5
            once("name", dict(zip(_NAME_PARTS, parts[:5], strict=True)), line)
        elif name == "NICKNAME":
            payload["nicknames"] += _list(line.value)
        elif name == "ORG":
            org_name, *units = _components(line.value)
            payload["organizations"].append({"name": org_name, "units": units})
        elif name in ("TITLE", "ROLE", "NOTE"):
            payload[{"TITLE": "titles", "ROLE": "roles", "NOTE": "notes"}[name]].append(
                unescape(line.value)
            )
        elif name == "CATEGORIES":
            payload["categories"] += _list(line.value)
        elif name in ("BDAY", *_ANNIVERSARY_PROPS):
            value = _partial_date(line)
            key = "birthday" if name == "BDAY" else "anniversary"
            if value is None:
                extras.append(line.text)
            else:
                once(key, value, line)
        elif name == "PHOTO" and line.value.strip():
            once("photo", _photo(line), line)
        elif name == "RELATED" and line.value.strip():
            payload["related"].append({"value": unescape(line.value), "types": line.types})
        elif name in _KIND_PROPS and line.value.strip().lower() in ("individual", "group", "org",
                                                                      "location"):  # fmt: skip
            once("kind", line.value.strip().lower(), line)
        elif name == "X-ABSHOWAS" and line.value.strip().upper() == "COMPANY":
            once("kind", "org", line)
        elif name in _MEMBER_PROPS and line.value.strip():
            payload["members"].append(line.value.strip())
        else:
            extras.append(line.text)
        if name in ("FN", "N", "ORG", "TITLE", "ROLE", "NOTE", "NICKNAME", "CATEGORIES", "UID",
                    "RELATED", "PHOTO", "BDAY", *_ANNIVERSARY_PROPS):  # fmt: skip
            extra = sorted(set(line.params) - _KEPT_PARAMS)
            if extra and line.text not in extras:
                losses.lose(_field_of(name), f"{name} parameter(s) {', '.join(extra)} not kept")
    if extras:
        provider_data[FORMAT] = {"properties": extras}
    if provider_data:
        payload["provider_data"] = provider_data
    return payload


def _field_of(name: str) -> str:
    return {"FN": "full_name", "N": "name", "ORG": "organizations", "TITLE": "titles",
            "ROLE": "roles", "NOTE": "notes", "NICKNAME": "nicknames", "UID": "uid",
            "CATEGORIES": "categories", "RELATED": "related", "PHOTO": "photo",
            "BDAY": "birthday"}.get(name, "anniversary")  # fmt: skip


def generated_uid(lines: Sequence[Line]) -> str:
    """A stable UID for a card that has none, so re-reading the same card gives the same one."""
    digest = hashlib.sha256("\n".join(line.text for line in lines).encode()).hexdigest()
    return str(uuid.uuid5(_UID_NAMESPACE, digest))


def contact_record(
    connector: str,
    native_id: str,
    lines: Sequence[Line],
    *,
    parent: str,
    where: str,
    generated: str | None = None,
) -> ExportRecord:
    """The export record for one card: the contact, what it could not hold, and the original.

    ``generated`` is the UID made up for a card that had none (see :func:`generated_uid`).
    """
    losses = Losses()
    payload = contact_payload(lines, losses)
    if generated:
        payload["uid"] = generated
        losses.lose("uid", "card had no UID; one was generated from its contents")
    try:
        item = contact_item(connector, native_id, payload, parent=parent)
    except ValidationError as exc:
        first = exc.errors()[0]
        raise ConnectorError(
            f"{where}: card {payload.get('uid')} cannot be represented: "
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
    return ExportRecord(item=item, losses=records, raw=text.encode(), raw_name=raw_name(native_id))


def card_uid(lines: Sequence[Line]) -> str | None:
    """The card's UID, or ``None`` if it has none."""
    return next((ln.value.strip() for ln in lines if ln.name == "UID" and ln.value.strip()), None)


def contact_losses(item: Item) -> tuple[LossRecord, ...]:
    """What writing contact ``item`` as a vCard changes (declared before migrating)."""
    return tuple(
        LossRecord(usmp_id=item.usmp_id, field=f, reason=LossReason.VALUE_CONVERTED,
                   stage="import", detail="vCard cannot store this value exactly")
        for f in unstorable_fields(item.payload)
    )  # fmt: skip


def marker(lines: Sequence[Line], name: str) -> str | None:
    for line in lines:
        if line.name == name and USMP_ID_PATTERN.fullmatch(line.value.strip()):
            return line.value.strip()
    return None


# --- Writing -----------------------------------------------------------------------------------


def fold(line: str) -> str:
    """Fold at 75 octets without splitting a UTF-8 character (RFC 6350 §3.2)."""
    out: list[str] = []
    current, size = "", 0
    for ch in line:
        width = len(ch.encode())
        if size + width > (75 if not out else 74):
            out.append(current)
            current, size = "", 0
        current += ch
        size += width
    out.append(current)
    return "\r\n ".join(out)


def _params(types: Sequence[str], pref: int | None, extra: Sequence[str] = ()) -> str:
    tokens = [*extra, *(t.upper() for t in types)]
    if pref == 1:
        tokens.append("PREF")
    text = f";TYPE={','.join(tokens)}" if tokens else ""
    return text + (f";PREF={pref}" if pref is not None and pref > 1 else "")


def _param(value: str) -> str:
    """A parameter value, quoted when it holds characters that would end it."""
    value = value.replace('"', "'")
    return f'"{value}"' if re.search(r"[;:,]", value) else value


def card_lines(payload: Mapping[str, Any], markers: Mapping[str, str] | None = None) -> list[str]:
    """The (unfolded) lines of a vCard 3.0 for a canonical contact payload."""
    provider_data = dict(payload.get("provider_data", {}))
    extras = [str(p) for p in provider_data.pop(FORMAT, {}).get("properties", [])]
    taken = {
        (parsed.group or "").lower()
        for parsed in (parse_line(e) for e in extras)
        if parsed is not None
    }
    counter = 0

    def group_for(label: str | None) -> tuple[str, list[str]]:
        nonlocal counter
        if label is None:
            return "", []
        counter += 1
        while f"item{counter}" in taken:
            counter += 1
        group = f"item{counter}"
        return f"{group}.", [f"{group}.X-ABLabel:{escape(label)}"]

    name = payload.get("name", {})
    lines = [
        "VERSION:3.0",
        "PRODID:-//USMP//usmp-protocol//EN",
        f"UID:{payload['uid']}",
        f"FN:{escape(payload.get('full_name', ''))}",
        # Commas in name parts separate several names (Ann,Marie), so they stay unescaped.
        "N:" + ";".join(escape(name.get(p, "")).replace("\\,", ",") for p in _NAME_PARTS),
    ]
    kind = payload.get("kind", "individual")
    if kind == "group":
        lines.append("X-ADDRESSBOOKSERVER-KIND:group")
    elif kind == "org":
        lines.append("X-ABShowAs:COMPANY")
    elif kind == "location":
        lines.append("KIND:location")
    if payload.get("nicknames"):
        lines.append("NICKNAME:" + ",".join(escape(n) for n in payload["nicknames"]))
    for org in payload.get("organizations", []):
        parts = [org.get("name", ""), *org.get("units", [])]
        lines.append("ORG:" + ";".join(escape(p) for p in parts))
    lines += [f"TITLE:{escape(t)}" for t in payload.get("titles", [])]
    lines += [f"ROLE:{escape(r)}" for r in payload.get("roles", [])]
    for prop, key in _ENTRY_PROPS.items():
        for entry in payload.get(key, []):
            prefix, label_lines = group_for(entry.get("label"))
            params = _params(entry.get("types", []), entry.get("pref"),
                             ["INTERNET"] if prop == "EMAIL" else [])  # fmt: skip
            if entry.get("service"):
                params += f";X-SERVICE-TYPE={_param(entry['service'])}"
            if prop == "EMAIL":
                value = escape(entry["address"])
            elif prop == "TEL":
                value = escape(entry["number"])
            elif prop == "ADR":
                value = ";".join(escape(entry.get(p, "")) for p in _ADR_PARTS)
            else:
                value = escape(entry["uri"])  # text escaping, as Apple writes it
            lines.append(f"{prefix}{prop}{params}:{value}")
            lines += label_lines
    if "birthday" in payload:
        lines.append(f"BDAY:{payload['birthday']}")
    if "anniversary" in payload:
        lines.append(f"X-ANNIVERSARY:{payload['anniversary']}")
    lines += [f"NOTE:{escape(n)}" for n in payload.get("notes", [])]
    if payload.get("categories"):
        lines.append("CATEGORIES:" + ",".join(escape(c) for c in payload["categories"]))
    if "photo" in payload:
        photo = str(payload["photo"])
        if match := _DATA_PHOTO.fullmatch(photo):
            lines.append(f"PHOTO;ENCODING=b;TYPE={match[1].upper()}:{match[2]}")
        else:
            lines.append(f"PHOTO;VALUE=uri:{photo}")
    for rel in payload.get("related", []):
        lines.append(f"RELATED{_params(rel.get('types', []), None)}:{escape(rel['value'])}")
    lines += [f"X-ADDRESSBOOKSERVER-MEMBER:{m}" for m in payload.get("members", [])]
    lines += extras
    if provider_data:
        data = json.dumps(provider_data, sort_keys=True, separators=(",", ":"))
        lines.append(f"{PROVIDER_DATA}:{base64.b64encode(data.encode()).decode()}")
    for key, value in (markers or {}).items():
        lines.append(f"{key}:{value}")
    return lines


def build_vcard(payload: Mapping[str, Any], markers: Mapping[str, str] | None = None) -> str:
    body = "".join(fold(line) + "\r\n" for line in card_lines(payload, markers))
    return f"BEGIN:VCARD\r\n{body}END:VCARD\r\n"


def unstorable_fields(payload: Mapping[str, Any]) -> list[str]:
    """Fields of ``payload`` that would not survive being written as a vCard and read back.

    Writers report these as declared losses instead of letting verification find a mismatch.
    """
    lines = next(cards(build_vcard(payload)))
    back = contact_payload(lines, Losses())
    try:
        result = Contact.model_validate(back).model_dump(mode="json", exclude_defaults=True)
    except ValidationError:
        return sorted(payload)
    return sorted(k for k in {*payload, *result} if result.get(k) != payload.get(k))


def contacts_capabilities(
    connector: str, display_name: str, book_fields: Sequence[str] = ("name",)
) -> CapabilityManifest:
    """Every contact field; by default an address book's name only (vCard files have nowhere for
    more)."""
    return CapabilityManifest(
        connector=connector,
        display_name=display_name,
        version="1",
        domains=[
            DomainCapability(
                domain="contacts",
                schema_version=1,
                types=[
                    TypeCapability(
                        type="address_book",
                        read_fields=list(book_fields),
                        write_fields=list(book_fields),
                    ),
                    TypeCapability(
                        type="contact", read_fields=CONTACTS_FIELDS, write_fields=CONTACTS_FIELDS
                    ),
                ],
            )
        ],
    )


def raw_name(native_id: str) -> str:
    return hashlib.sha256(native_id.encode()).hexdigest()[:32] + ".vcf"
