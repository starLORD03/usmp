"""Google Contacts, through the People API.

Install with ``pip install usmp-protocol[google]``, enable the People API in the Google Cloud
project of your OAuth client, and sign in once for contacts::

    usmp auth google --client-secrets client_secret.json --contacts            # read-only
    usmp auth google --client-secrets client_secret.json --contacts --write    # for targets

Then use ``google_contacts:account=you@gmail.com``. The contacts sign-in is a separate token
from the calendar one, so signing in for contacts never disturbs ``google:`` migrations.

Google has one contacts list, so it is one address book: as a target everything goes into it (the
address book's own name and description are declared as losses). Labels are ``categories``; a
group card (``kind: group``) becomes a label of its own, holding its members. Google-only details
(starred, genders, custom fields, …) are kept in ``provider_data.google``.

Nothing is lost silently, and as little as possible is lost at all. Each contact is written in
Google's own fields, so it looks right in Google Contacts. Where a field would not read back
exactly (vCard types Google has no word for, a preferred email, a second note, another
provider's details), the original value is also kept in the contact's private ``clientData``,
with a fingerprint of how Google shows it. Reading restores the original only while Google's
version is unchanged, so edits made in Google later always win. Values too large to keep are
declared before migrating.

As a source, the session refuses everything except GET.
"""

import base64
import hashlib
import json
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any, ClassVar

from pydantic import ValidationError

from usmp.connectors._ical import NOT_MARKED
from usmp.connectors._vcard import CONTACTS_FIELDS, USMP_ID_PATTERN
from usmp.connectors.gcal import _Api, session_factory
from usmp.core.hashing import canonical_json
from usmp.core.models import (
    CapabilityManifest,
    DomainCapability,
    Item,
    LossReason,
    LossRecord,
    TypeCapability,
)
from usmp.domains.contacts import address_book_item, canonicalize, contact_item
from usmp.sdk.connector import (
    Connector,
    ConnectorError,
    ExportRecord,
    Reader,
    Removal,
    RemovalOutcome,
    RemovalResult,
    Writer,
    WriteResult,
)

NAME = "google_contacts"
DOMAIN = "contacts"
API = "https://people.googleapis.com/v1"
BOOK_ID = "people/me"
"""Native id of the one address book: the account's contacts."""
BOOK_NAME = "Google Contacts"

_MAPPED = ("names", "nicknames", "organizations", "emailAddresses", "phoneNumbers", "addresses",
           "urls", "imClients", "birthdays", "biographies", "relations")  # fmt: skip
# People fields with no place in the model, kept as they are in provider_data.google.
_GOOGLE_ONLY = ("calendarUrls", "externalIds", "fileAses", "genders", "interests", "locales",
                "locations", "miscKeywords", "occupations", "sipAddresses", "skills",
                "userDefined")  # fmt: skip
# Google returns these but does not take them when creating a contact.
_READ_ONLY = frozenset({"fileAses", "skills"})
# System labels a contact can be put in; others (friends, family, …) are only read.
_WRITABLE_SYSTEM = frozenset({"starred"})
PERSON_FIELDS = ",".join(
    sorted({*_MAPPED, *_GOOGLE_ONLY, "events", "photos", "memberships", "clientData"})
)
GROUP_FIELDS = "clientData,groupType,memberCount,name"
_BATCH = 200  # people per batchGet and batchCreateContacts request (Google's limit)
_DELETE_BATCH = 500  # people per batchDeleteContacts request (Google's limit)
_MEMBERS_BATCH = 1000  # people added to a label per request
_MAX_MEMBERS = 10000

_USMP_KEY = "usmp_id"  # clientData key marking contacts and group labels USMP wrote
_UID_KEY = "usmp_uid"  # the contact's UID: Google has none
_LABEL_KEY = "usmp_label"  # marks a label USMP created for a category
_KEEP = "usmp.f."  # + field + "." + n: a chunk of the field's original value (JSON)
_HASH = "usmp.h."  # + field: fingerprint of the field as Google shows it
_CHUNK = 1000
_KEEP_LIMIT = 8000  # longest original value (JSON) kept beside a contact
_MY_CONTACTS = "contactGroups/myContacts"
_DATA_PHOTO = re.compile(r"^data:image/[a-z0-9.+-]+;base64,([A-Za-z0-9+/=]+)$")
_TOKEN = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
_GONE = frozenset({404, 410})

_OUTPUT_ONLY = frozenset({"metadata", "formattedType", "canonicalForm", "formattedProtocol"})
_FIELD_OUTPUT = {
    "names": frozenset({"displayName", "displayNameLastFirst"}),
    "genders": frozenset({"formattedValue"}),
}
_NAME_PARTS = (("prefixes", "honorificPrefix"), ("given", "givenName"),
               ("additional", "middleName"), ("family", "familyName"),
               ("suffixes", "honorificSuffix"))  # fmt: skip
_ADDRESS_PARTS = (("po_box", "poBox"), ("extended", "extendedAddress"),
                  ("street", "streetAddress"), ("locality", "city"), ("region", "region"),
                  ("postal_code", "postalCode"), ("country", "country"))  # fmt: skip
_PHONE_OUT = {
    frozenset({"cell"}): "mobile",
    frozenset({"cell", "work"}): "workMobile",
    frozenset({"fax", "home"}): "homeFax",
    frozenset({"fax", "work"}): "workFax",
    frozenset({"fax"}): "otherFax",
    frozenset({"pager"}): "pager",
    frozenset({"pager", "work"}): "workPager",
}
_PHONE_IN = {google: sorted(types) for types, google in _PHONE_OUT.items()}

TOO_LARGE = "too large to keep exactly in Google Contacts"
ONE_LIST = "Google has one contacts list; it stays"


def capabilities() -> CapabilityManifest:
    return CapabilityManifest(
        connector=NAME,
        display_name="Google Contacts",
        version="1",
        domains=[
            DomainCapability(
                domain=DOMAIN,
                schema_version=1,
                types=[
                    # One contacts list: an address book's name can be read, never written.
                    TypeCapability(type="address_book", read_fields=["name"], write_fields=[]),
                    TypeCapability(
                        type="contact", read_fields=CONTACTS_FIELDS, write_fields=CONTACTS_FIELDS
                    ),
                ],
            )
        ],
    )


class _PeopleApi(_Api):
    base = API
    service = "Google Contacts"
    api_name = "People API"
    enable_url = "https://console.cloud.google.com/apis/library/people.googleapis.com"
    auth_command = "usmp auth google --contacts"
    conflict = "the contact or label already exists in Google Contacts"


# --- Mapping: canonical <-> People fields -------------------------------------------------------


def _strs(value: Any) -> list[str]:
    return [str(v) for v in value] if isinstance(value, list) else []


def _fingerprint(value: Any) -> str:
    return hashlib.sha256(canonical_json(value)).hexdigest()[:16]


def _clean(name: str, entries: Any) -> list[dict[str, Any]]:
    """Google's entries for field ``name`` without what Google adds itself."""
    drop = _OUTPUT_ONLY | _FIELD_OUTPUT.get(name, frozenset())
    out = []
    for entry in entries if isinstance(entries, list) else ():
        if not isinstance(entry, dict):
            continue
        kept = {k: v for k, v in entry.items() if k not in drop}
        if name == "addresses" and any(entry.get(g) for _, g in _ADDRESS_PARTS):
            kept.pop("formattedValue", None)  # built by Google from the parts
        if kept:
            out.append(kept)
    return out


def _type_out(entry: Mapping[str, Any]) -> str | None:
    if entry.get("label"):
        return str(entry["label"])
    types = [t for t in entry.get("types", []) if t not in ("pref", "internet")]
    return str(types[0]) if types else None


def _type_in(value: Any) -> dict[str, Any]:
    if not isinstance(value, str) or not value.strip():
        return {}
    return {"types": [value]} if _TOKEN.fullmatch(value) else {"label": value}


def _phone_type_out(entry: Mapping[str, Any]) -> str | None:
    if entry.get("label"):
        return str(entry["label"])
    types = frozenset(entry.get("types", [])) - {"voice", "pref"}
    if types in _PHONE_OUT:
        return _PHONE_OUT[types]
    return min(types) if types else None


def _phone_type_in(value: Any) -> dict[str, Any]:
    return {"types": _PHONE_IN[value]} if value in _PHONE_IN else _type_in(value)


def _typed(google: dict[str, Any], kind: str | None) -> dict[str, Any]:
    if kind:
        google["type"] = kind
    return google


def _date_out(value: str) -> dict[str, int]:
    if value.startswith("--"):
        return {"month": int(value[2:4]), "day": int(value[5:7])}
    return {"year": int(value[:4]), "month": int(value[5:7]), "day": int(value[8:10])}


def _date_in(value: Any) -> str | None:
    if not isinstance(value, dict) or set(value) - {"year", "month", "day"}:
        return None
    month, day, year = value.get("month"), value.get("day"), value.get("year")
    if not isinstance(month, int) or not isinstance(day, int):
        return None
    try:
        if isinstance(year, int) and year > 0:
            return date(year, month, day).isoformat()
        if year is None:
            date(2000, month, day)  # a leap year, so 29 February is valid
            return f"--{month:02d}-{day:02d}"
    except ValueError:
        return None
    return None


def _people_fields(payload: Mapping[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """The People fields that show ``payload`` in Google Contacts (without memberships)."""
    out: dict[str, list[dict[str, Any]]] = {}
    name = payload.get("name") or {}
    names = {google: name[ours] for ours, google in _NAME_PARTS if name.get(ours)}
    if payload.get("full_name"):
        names["unstructuredName"] = payload["full_name"]
    if names:
        out["names"] = [names]
    if payload.get("nicknames"):
        out["nicknames"] = [{"value": v} for v in payload["nicknames"]]
    orgs, titles = payload.get("organizations", []), payload.get("titles", [])
    roles = payload.get("roles", [])
    entries = []
    for n in range(max(len(orgs), len(titles), len(roles))):
        entry: dict[str, Any] = {}
        org = orgs[n] if n < len(orgs) else {}
        if org.get("name"):
            entry["name"] = org["name"]
        if org.get("units"):
            entry["department"] = ", ".join(org["units"])
        if n < len(titles):
            entry["title"] = titles[n]
        if n < len(roles):
            entry["jobDescription"] = roles[n]
        if entry:
            entries.append(entry)
    if entries:
        out["organizations"] = entries
    if payload.get("emails"):
        out["emailAddresses"] = [
            _typed({"value": e["address"]}, _type_out(e)) for e in payload["emails"]
        ]
    if payload.get("phones"):
        out["phoneNumbers"] = [
            _typed({"value": p["number"]}, _phone_type_out(p)) for p in payload["phones"]
        ]
    if payload.get("addresses"):
        out["addresses"] = [
            _typed({g: a[ours] for ours, g in _ADDRESS_PARTS if a.get(ours)}, _type_out(a))
            for a in payload["addresses"]
        ]
    if payload.get("urls"):
        out["urls"] = [_typed({"value": u["uri"]}, _type_out(u)) for u in payload["urls"]]
    if payload.get("online_services"):
        clients = []
        for link in payload["online_services"]:
            scheme, sep, rest = str(link["uri"]).partition(":")
            entry = {"username": rest if sep else scheme}
            protocol = link.get("service") or (scheme if sep else None)
            if protocol:
                entry["protocol"] = protocol
            clients.append(_typed(entry, _type_out(link)))
        out["imClients"] = clients
    if payload.get("birthday"):
        out["birthdays"] = [{"date": _date_out(payload["birthday"])}]
    if payload.get("anniversary"):
        out["events"] = [{"date": _date_out(payload["anniversary"]), "type": "anniversary"}]
    if payload.get("notes"):
        out["biographies"] = [{"value": "\n\n".join(payload["notes"]), "contentType": "TEXT_PLAIN"}]
    if payload.get("related"):
        out["relations"] = [
            {"person": r["value"], **({"type": r["types"][0]} if r.get("types") else {})}
            for r in payload["related"]
        ]
    return out


def _payload_fields(fields: Mapping[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """The canonical fields that cleaned People ``fields`` hold (the reverse of _people_fields)."""
    out: dict[str, Any] = {}
    for entry in fields.get("names", [])[:1]:
        name = {ours: entry[g] for ours, g in _NAME_PARTS if entry.get(g)}
        if name:
            out["name"] = name
        if entry.get("unstructuredName"):
            out["full_name"] = entry["unstructuredName"]
    if nicknames := [e["value"] for e in fields.get("nicknames", []) if e.get("value")]:
        out["nicknames"] = nicknames
    orgs, titles, roles = [], [], []
    for entry in fields.get("organizations", []):
        org: dict[str, Any] = {}
        if entry.get("name"):
            org["name"] = entry["name"]
        if entry.get("department"):
            org["units"] = [entry["department"]]
        if org:
            orgs.append(org)
        if entry.get("title"):
            titles.append(entry["title"])
        if entry.get("jobDescription"):
            roles.append(entry["jobDescription"])
    for key, values in (("organizations", orgs), ("titles", titles), ("roles", roles)):
        if values:
            out[key] = values
    emails = [
        {"address": e["value"], **_type_in(e.get("type"))}
        for e in fields.get("emailAddresses", [])
        if e.get("value")
    ]
    phones = [
        {"number": p["value"], **_phone_type_in(p.get("type"))}
        for p in fields.get("phoneNumbers", [])
        if p.get("value")
    ]
    addresses = []
    for entry in fields.get("addresses", []):
        address = {ours: entry[g] for ours, g in _ADDRESS_PARTS if entry.get(g)}
        if not address and entry.get("formattedValue"):
            address = {"street": entry["formattedValue"]}  # only a one-line address was given
        if address:
            addresses.append({**address, **_type_in(entry.get("type"))})
    urls = [
        {"uri": u["value"], **_type_in(u.get("type"))}
        for u in fields.get("urls", [])
        if u.get("value")
    ]
    services = []
    for entry in fields.get("imClients", []):
        if not entry.get("username"):
            continue
        protocol = entry.get("protocol")
        link = {"uri": f"{protocol}:{entry['username']}" if protocol else entry["username"]}
        if protocol:
            link["service"] = protocol
        services.append({**link, **_type_in(entry.get("type"))})
    for key, values in (("emails", emails), ("phones", phones), ("addresses", addresses),
                        ("urls", urls), ("online_services", services)):  # fmt: skip
        if values:
            out[key] = values
    for entry in fields.get("birthdays", [])[:1]:
        if birthday := _date_in(entry.get("date")):
            out["birthday"] = birthday
    for entry in fields.get("events", [])[:1]:
        if entry.get("type") == "anniversary" and (anniversary := _date_in(entry.get("date"))):
            out["anniversary"] = anniversary
    for entry in fields.get("biographies", [])[:1]:
        if entry.get("value"):
            out["notes"] = [entry["value"]]
    related = [
        {
            "value": r["person"],
            **({"types": [r["type"]]} if _TOKEN.fullmatch(r.get("type") or "") else {}),
        }
        for r in fields.get("relations", [])
        if r.get("person")
    ]
    if related:
        out["related"] = related
    return out


def _canonical(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    try:
        return canonicalize("contact", payload)
    except (ValidationError, ValueError):
        return None


def _derived(name: str, entries: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The canonical fields one People field holds, or ``None`` if they are not valid."""
    found = _canonical({"uid": "-", **_payload_fields({name: entries})})
    if found is not None:
        found.pop("uid")
    return found


def _split_events(
    entries: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """``(anniversary event, other events)``: the first anniversary that maps exactly."""
    for n, entry in enumerate(entries):
        if entry.get("type") != "anniversary":
            continue
        derived = _derived("events", [entry])
        if derived and _people_fields(derived).get("events") == [entry]:
            return [entry], entries[:n] + entries[n + 1 :]
        break
    return [], entries


def _native(
    person: Mapping[str, Any],
    *,
    categories: Sequence[str] = (),
    system: Sequence[str] = (),
    photo: str | None = None,
) -> dict[str, Any]:
    """The canonical payload a person shows in Google, before kept originals are restored.

    Fields our mapping would not give back exactly are also kept as Google has them in
    ``provider_data.google``, so writing the contact back to Google restores them.
    """
    payload: dict[str, Any] = {}
    google: dict[str, Any] = {}
    for name in _MAPPED:
        entries = _clean(name, person.get(name))
        if not entries:
            continue
        derived = _derived(name, entries)
        if derived:
            payload.update(derived)
        if not derived or _people_fields(derived).get(name) != entries:
            google[name] = entries
    anniversary, others = _split_events(_clean("events", person.get("events")))
    if anniversary:
        payload.update(_derived("events", anniversary) or {})
    if others:
        google["events"] = others
    for name in _GOOGLE_ONLY:
        if entries := _clean(name, person.get(name)):
            google[name] = entries
    client = [
        {"key": e["key"], "value": e.get("value", "")}
        for e in _clean("clientData", person.get("clientData"))
        if e.get("key") and not str(e["key"]).startswith("usmp")
    ]
    if client:
        google["clientData"] = client
    if system:
        google["memberships"] = sorted(system)
    if categories:
        payload["categories"] = list(categories)
    if photo:
        payload["photo"] = photo
    if google:
        payload["provider_data"] = {"google": google}
    return payload


def _client(entries: Any) -> dict[str, str]:
    items = entries if isinstance(entries, list) else []
    return {
        str(e["key"]): str(e.get("value", ""))
        for e in items
        if isinstance(e, dict) and e.get("key")
    }


def _marker(entries: Any) -> str | None:
    value = _client(entries).get(_USMP_KEY, "")
    return value if USMP_ID_PATTERN.fullmatch(value) else None


def _restore(native: dict[str, Any], client: Mapping[str, str]) -> dict[str, Any]:
    """``native`` with each kept original whose field Google still shows as written."""
    restored = dict(native)
    for key, fingerprint in client.items():
        if not key.startswith(_HASH):
            continue
        name = key[len(_HASH) :]
        if _fingerprint(native.get(name)) != fingerprint:
            continue  # changed in Google since it was written: Google's version wins
        chunks, n = [], 0
        while f"{_KEEP}{name}.{n}" in client:
            chunks.append(client[f"{_KEEP}{name}.{n}"])
            n += 1
        try:
            value = json.loads("".join(chunks))
        except ValueError:
            continue
        if value is None:
            restored.pop(name, None)
        else:
            restored[name] = value
    return restored


def _keep(name: str, original: Any, shown: Any) -> list[dict[str, str]]:
    """clientData entries keeping ``original`` while Google shows ``shown``."""
    text = json.dumps(original, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    entries = [
        {"key": f"{_KEEP}{name}.{n}", "value": text[start : start + _CHUNK]}
        for n, start in enumerate(range(0, len(text), _CHUNK))
    ]
    return [*entries, {"key": f"{_HASH}{name}", "value": _fingerprint(shown)}]


def _too_large(original: Any) -> bool:
    return len(json.dumps(original, ensure_ascii=False, separators=(",", ":"))) > _KEEP_LIMIT


@dataclass
class _Plan:
    """How one contact is written: Google's fields, kept originals, and what still changes."""

    body: dict[str, Any]
    client: list[dict[str, str]]
    changed: list[tuple[str, str]]
    system: list[str] = field(default_factory=list)
    photo: bytes | None = None


def _person_plan(payload: Mapping[str, Any], renamed: Mapping[str, str] | None = None) -> _Plan:
    """``renamed``: categories stored under another label name, because theirs was taken."""
    body: dict[str, Any] = dict(_people_fields(payload))
    google = (payload.get("provider_data") or {}).get("google") or {}
    for name in _MAPPED:
        # Google's own version of a field read from Google, unless the contact changed since.
        kept = google.get(name)
        if isinstance(kept, list) and _derived(name, kept) == _derived(name, body.get(name, [])):
            body[name] = kept
    if isinstance(google.get("events"), list):
        body["events"] = [*body.get("events", []), *google["events"]]
    for name in _GOOGLE_ONLY:
        if isinstance(google.get(name), list) and name not in _READ_ONLY:
            body[name] = google[name]
    client = [
        {"key": str(e["key"]), "value": str(e.get("value", ""))}
        for e in google.get("clientData", [])
        if isinstance(e, dict) and e.get("key")
    ]
    system = [s for s in google.get("memberships", []) if s in _WRITABLE_SYSTEM]
    photo: bytes | None = None
    match = _DATA_PHOTO.fullmatch(str(payload.get("photo") or ""))
    if match:
        photo = base64.b64decode(match[1])
    as_written = {**body, "clientData": client}
    labels = sorted({(renamed or {}).get(c, c) for c in _strs(payload.get("categories"))})
    native = _native(as_written, categories=labels, system=system)
    shown = _canonical({**native, "uid": payload["uid"]}) or {"uid": payload["uid"]}
    changed: list[tuple[str, str]] = []
    for name in sorted({*payload, *shown} - {"uid", "photo"}):
        if shown.get(name) != payload.get(name):
            if _too_large(payload.get(name)):
                changed.append((name, TOO_LARGE))
            else:
                client += _keep(name, payload.get(name), shown.get(name))
    if payload.get("photo") and photo is None:
        client += _keep("photo", payload["photo"], None)  # a link: Google only takes uploads
    elif photo is not None and _too_large(payload["photo"]):
        changed.append(("photo", "Google re-encodes uploaded photos; " + TOO_LARGE))
    return _Plan(body, client, changed, system, photo)


def _group_name(payload: Mapping[str, Any]) -> str:
    name = payload.get("name") or {}
    return str(payload.get("full_name") or name.get("given") or name.get("family") or "Group")


def _member_uri(uid: str) -> str:
    return uid if ":" in uid else f"urn:uuid:{uid}"


def _member_lookup(uids: Iterable[str]) -> dict[str, str]:
    """Member URI (``urn:uuid:…`` or the bare UID) -> contact UID."""
    lookup: dict[str, str] = {}
    for uid in uids:
        lookup.setdefault(uid, uid)
        lookup.setdefault(f"urn:uuid:{uid}", uid)
    return lookup


def _group_plan(
    payload: Mapping[str, Any], label: str, member_uids: Sequence[str]
) -> tuple[list[dict[str, str]], list[tuple[str, str]]]:
    shown = _group_payload(str(payload["uid"]), label, member_uids)
    client: list[dict[str, str]] = []
    changed: list[tuple[str, str]] = []
    for name in sorted({*payload, *shown} - {"uid"}):
        if shown.get(name) != payload.get(name):
            if _too_large(payload.get(name)):
                changed.append((name, TOO_LARGE))
            else:
                client += _keep(name, payload.get(name), shown.get(name))
    return client, changed


def _group_payload(uid: str, label: str, member_uids: Iterable[str]) -> dict[str, Any]:
    payload: dict[str, Any] = {"uid": uid, "kind": "group", "full_name": label}
    members = sorted(_member_uri(u) for u in member_uids)
    if members:
        payload["members"] = members
    return _canonical(payload) or payload


def _loss(item: Item, name: str, detail: str) -> LossRecord:
    return LossRecord(usmp_id=item.usmp_id, field=name, reason=LossReason.VALUE_CONVERTED,
                      stage="import", detail=detail)  # fmt: skip


def _plan_losses(item: Item, member_uids: Sequence[str] = ()) -> tuple[LossRecord, ...]:
    if item.payload.get("kind") == "group":
        changed = _group_plan(item.payload, _group_name(item.payload), member_uids)[1]
    else:
        changed = _person_plan(item.payload).changed
    return tuple(_loss(item, name, detail) for name, detail in changed)


def _chunks(values: Sequence[Any], size: int) -> Iterator[Sequence[Any]]:
    for start in range(0, len(values), size):
        yield values[start : start + size]


# --- Reading -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Label:
    resource: str
    name: str
    system: bool
    client: Mapping[str, str]

    @property
    def marker(self) -> str | None:
        value = self.client.get(_USMP_KEY, "")
        return value if USMP_ID_PATTERN.fullmatch(value) else None

    @property
    def category(self) -> bool:
        """A label of the user's that is a category of its members (not a group card USMP
        wrote, and not one of Google's own labels: those are kept in provider_data)."""
        return not self.system and self.marker is None


def _label(group: Mapping[str, Any]) -> _Label:
    system = group.get("groupType") == "SYSTEM_CONTACT_GROUP"
    name = group.get("formattedName") if system else None
    return _Label(
        str(group["resourceName"]),
        str(name or group.get("name") or ""),
        system,
        _client(group.get("clientData")),
    )


def _labels(api: _PeopleApi) -> dict[str, _Label]:
    params = {"pageSize": 1000, "groupFields": f"{GROUP_FIELDS},metadata"}
    groups = api.pages("/contactGroups", params, key="contactGroups")
    return {g["resourceName"]: _label(g) for g in groups if not (g.get("metadata") or {}).get(
        "deleted")}  # fmt: skip


def _memberships(person: Mapping[str, Any]) -> list[str]:
    return [
        str(m["contactGroupMembership"]["contactGroupResourceName"])
        for m in person.get("memberships", [])
        if isinstance(m, dict) and (m.get("contactGroupMembership") or {}).get(
            "contactGroupResourceName")
    ]  # fmt: skip


def _photo(person: Mapping[str, Any]) -> str | None:
    for photo in person.get("photos", []):
        if isinstance(photo, dict) and photo.get("url") and not photo.get("default"):
            return str(photo["url"])
    return None


def _uid(person: Mapping[str, Any]) -> str:
    client = _client(person.get("clientData"))
    if _marker(person.get("clientData")) and client.get(_UID_KEY):
        return client[_UID_KEY]
    return str(person["resourceName"])


def _person_payload(person: Mapping[str, Any], labels: Mapping[str, _Label]) -> dict[str, Any]:
    categories, system = [], []
    for resource in _memberships(person):
        label = labels.get(resource)
        if label is None or resource == _MY_CONTACTS or label.marker:
            continue
        if label.category:
            categories.append(label.name)
        elif label.system:
            system.append(resource.removeprefix("contactGroups/"))
    native = _native(
        person, categories=sorted(set(categories)), system=system, photo=_photo(person)
    )
    native["uid"] = _uid(person)
    client = _client(person.get("clientData"))
    payload = _restore(native, client) if _marker(person.get("clientData")) else native
    found = _canonical(payload)
    if found is None:
        raise ConnectorError(f"Google contact {person['resourceName']} cannot be represented")
    return found


def _person_record(
    person: Mapping[str, Any], labels: Mapping[str, _Label], parent: str
) -> ExportRecord:
    resource = str(person["resourceName"])
    item = contact_item(NAME, resource, _person_payload(person, labels), parent=parent)
    raw = json.dumps(person, sort_keys=True, ensure_ascii=False).encode()
    return ExportRecord(item=item, raw=raw, raw_name=_raw_name(resource))


def _group_contact(label: _Label, member_uids: Iterable[str], parent: str) -> Item:
    uid = label.client.get(_UID_KEY) or label.resource
    payload = _restore(_group_payload(uid, label.name, member_uids), label.client)
    found = _canonical(payload)
    if found is None:
        raise ConnectorError(f"Google label {label.resource} cannot be represented")
    return contact_item(NAME, label.resource, found, parent=parent)


def _raw_name(resource: str) -> str:
    return hashlib.sha256(resource.encode()).hexdigest()[:32] + ".json"


def _book() -> Item:
    return address_book_item(NAME, BOOK_ID, {"name": BOOK_NAME})


def _connections(api: _PeopleApi, fields: str) -> Iterator[dict[str, Any]]:
    params = {"personFields": fields, "pageSize": 1000}
    return api.pages("/people/me/connections", params, key="connections")


class _ContactsReader(Reader):
    def __init__(self, api: _PeopleApi) -> None:
        self._api = api

    def read(self, domain: str) -> Iterator[ExportRecord]:
        if domain != DOMAIN:
            return
        labels = _labels(self._api)
        people = list(_connections(self._api, PERSON_FIELDS))
        book = _book()
        yield ExportRecord(item=book)
        members: dict[str, list[str]] = {}
        for person in people:
            yield _person_record(person, labels, book.usmp_id)
            for resource in _memberships(person):
                members.setdefault(resource, []).append(_uid(person))
        for resource, label in sorted(labels.items()):
            if label.marker and not label.system:
                item = _group_contact(label, members.get(resource, []), book.usmp_id)
                yield ExportRecord(item=item)


# --- Writing -------------------------------------------------------------------------------------


def _membership(resource: str) -> dict[str, Any]:
    return {"contactGroupMembership": {"contactGroupResourceName": resource}}


class _ContactsWriter(Writer):
    def __init__(self, api: _PeopleApi) -> None:
        self._api = api
        self._people: dict[str, str] = {}  # contact UID -> person an earlier run wrote
        # Group label an earlier run made -> its members' URIs, to finish an interrupted run.
        self._found_groups: dict[str, list[str]] = {}

    # --- what is there ---------------------------------------------------------------------

    def _marked_people(self, wanted: set[str] | None = None) -> dict[str, dict[str, Any]]:
        found = {}
        for person in _connections(self._api, "clientData"):
            mark = _marker(person.get("clientData"))
            if mark and (wanted is None or mark in wanted):
                found[mark] = person
        return found

    def already_written(
        self, items: Sequence[Item], known: Mapping[str, WriteResult]
    ) -> Iterator[WriteResult]:
        people = self._marked_people()
        groups = {
            label.marker: resource
            for resource, label in _labels(self._api).items()
            if label.marker and not label.system
        }
        for person in people.values():
            self._people[_uid(person)] = str(person["resourceName"])
        for item in items:
            if item.type == "address_book":
                yield WriteResult(item.usmp_id, BOOK_ID)
            elif item.type == "contact" and item.usmp_id in people:
                resource = str(people[item.usmp_id]["resourceName"])
                yield WriteResult(item.usmp_id, resource, _plan_losses(item))
            elif item.type == "contact" and item.usmp_id in groups:
                self._found_groups[groups[item.usmp_id]] = _strs(item.payload.get("members"))
                yield WriteResult(item.usmp_id, groups[item.usmp_id], _plan_losses(item))

    # --- writing ---------------------------------------------------------------------------

    @staticmethod
    def _unique(labels: Mapping[str, _Label], name: str) -> str:
        taken = {label.name.casefold() for label in labels.values() if not label.system}
        unique, n = name, 1
        while unique.casefold() in taken:
            n += 1
            unique = f"{name} ({n})"
        return unique

    def _create_label(
        self, labels: dict[str, _Label], unique: str, client: list[dict[str, str]]
    ) -> str:
        known = set(labels)

        def find() -> dict[str, Any] | None:
            for resource, label in _labels(self._api).items():
                if resource not in known and label.name == unique:
                    return {"resourceName": resource, "name": unique}
            return None

        body = {"contactGroup": {"name": unique, "clientData": client},
                "readGroupFields": GROUP_FIELDS}  # fmt: skip
        group = self._api.call("POST", "/contactGroups", body=body, recover=find)
        resource = str(group["resourceName"])
        labels[resource] = _Label(resource, unique, False, _client(client))
        return resource

    def write(self, items: Iterable[Item]) -> Iterator[WriteResult]:
        items = list(items)
        for item in items:
            if item.domain != DOMAIN or item.type not in ("address_book", "contact"):
                raise ConnectorError(
                    f"cannot write {item.domain}/{item.type} items to Google Contacts"
                )
        for item in items:
            if item.type == "address_book":
                yield WriteResult(item.usmp_id, BOOK_ID, created=False)
        contacts = [i for i in items if i.type == "contact"]
        if not contacts:
            return
        groups = [i for i in contacts if i.payload.get("kind") == "group"]
        people = [i for i in contacts if i.payload.get("kind") != "group"]
        labels = _labels(self._api)
        lookup = _member_lookup([*self._people, *(str(i.payload["uid"]) for i in people)])

        # Category labels first, so a group card never takes a category's name.
        by_name = {label.name: r for r, label in labels.items() if label.category}
        renamed: dict[str, str] = {}  # category -> label name, when the name was taken
        for name in sorted({c for i in people for c in _strs(i.payload.get("categories"))}):
            if name not in by_name:
                unique = self._unique(labels, name)
                by_name[name] = self._create_label(
                    labels, unique, [{"key": _LABEL_KEY, "value": "1"}]
                )
                if unique != name:
                    renamed[name] = unique

        for batch in _chunks(people, _BATCH):
            plans = {item.usmp_id: _person_plan(item.payload, renamed) for item in batch}
            bodies = {}
            for item in batch:
                plan = plans[item.usmp_id]
                groups_of = [_MY_CONTACTS]
                groups_of += [f"contactGroups/{s}" for s in plan.system]
                groups_of += [by_name[c] for c in _strs(item.payload.get("categories"))]
                marks = [{"key": _USMP_KEY, "value": item.usmp_id},
                         {"key": _UID_KEY, "value": str(item.payload["uid"])}]  # fmt: skip
                bodies[item.usmp_id] = {
                    **plan.body,
                    "memberships": [_membership(g) for g in dict.fromkeys(groups_of)],
                    "clientData": marks + plan.client,
                }
            created = self._create(bodies)
            for item in batch:
                plan = plans[item.usmp_id]
                person = created[item.usmp_id]
                resource = str(person["resourceName"])
                if plan.photo is not None:
                    self._upload_photo(person, item, plan)
                self._people[str(item.payload["uid"])] = resource
                losses = tuple(_loss(item, n, d) for n, d in plan.changed)
                yield WriteResult(item.usmp_id, resource, losses)

        made: list[tuple[Item, str, list[str], tuple[LossRecord, ...]]] = []
        for item in groups:
            members = [lookup[u] for u in _strs(item.payload.get("members")) if u in lookup]
            label = self._unique(labels, _group_name(item.payload))
            client, changed = _group_plan(item.payload, label, members)
            marks = [{"key": _USMP_KEY, "value": item.usmp_id},
                     {"key": _UID_KEY, "value": str(item.payload["uid"])}]  # fmt: skip
            resource = self._create_label(labels, label, marks + client)
            losses = tuple(_loss(item, n, d) for n, d in changed)
            made.append((item, resource, members, losses))

        # Labels an interrupted run made get the members written since.
        lookup = _member_lookup(self._people)
        for resource, uris in self._found_groups.items():
            self._add_members(resource, [lookup[u] for u in uris if u in lookup])
        for item, resource, member_uids, losses in made:
            self._add_members(resource, member_uids)
            yield WriteResult(item.usmp_id, resource, losses)

    def _add_members(self, resource: str, member_uids: Sequence[str]) -> None:
        members = [self._people[u] for u in member_uids if u in self._people]
        for batch in _chunks(members, _MEMBERS_BATCH):
            self._api.call("POST", f"/{resource}/members:modify",
                           body={"resourceNamesToAdd": list(batch)},
                           recover=lambda: None)  # fmt: skip  # adding twice is harmless

    def _create(self, bodies: Mapping[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """Create the people in ``bodies`` (by usmp_id), never twice, and return them."""
        pending = dict(bodies)
        created: dict[str, dict[str, Any]] = {}
        for _ in range(3):
            wanted = frozenset(pending)

            def recover(wanted: frozenset[str] = wanted) -> dict[str, Any] | None:
                found = self._marked_people(set(wanted))
                return {"recovered": list(found.values())} if found else None

            request = {
                "contacts": [{"contactPerson": body} for body in pending.values()],
                "readMask": "clientData,photos",
            }
            answer = self._api.call(
                "POST", "/people:batchCreateContacts", body=request, recover=recover
            )
            if "recovered" in answer:
                people = answer["recovered"]
            else:
                people = [r.get("person") or {} for r in answer.get("createdPeople", [])]
            for person in people:
                mark = _marker(person.get("clientData"))
                if mark in pending:
                    created[mark] = person
                    del pending[mark]
            if not pending:
                return created
        raise ConnectorError(
            f"Google Contacts did not save {len(pending)} contacts; run the migration again"
        )

    def _upload_photo(self, person: dict[str, Any], item: Item, plan: _Plan) -> None:
        resource = str(person["resourceName"])
        photo = base64.b64encode(plan.photo or b"").decode()
        answer = self._api.call(
            "PATCH",
            f"/{resource}:updateContactPhoto",
            body={"photoBytes": photo, "personFields": "clientData,photos"},
        )
        uploaded = answer.get("person") or {}
        if _too_large(item.payload["photo"]):
            return  # declared: Google keeps its re-encoded copy only
        # Keep the original next to Google's copy, fingerprinted by the uploaded photo's link.
        written = [{"key": k, "value": v} for k, v in _client(person.get("clientData")).items()]
        client = [*written, *_keep("photo", item.payload["photo"], _photo(uploaded))]
        mark = f"{_HASH}photo"

        def saved() -> bool:
            now = self._api.call("GET", f"/{resource}", params={"personFields": "clientData"})
            return mark in _client(now.get("clientData"))

        status = self._api.call(
            "PATCH",
            f"/{resource}:updateContact",
            params={"updatePersonFields": "clientData", "personFields": "clientData"},
            body={"etag": uploaded.get("etag"), "clientData": client},
            statuses=frozenset({400, 412}),
        )
        # A retried update whose first try went through fails its etag check.
        if isinstance(status, int) and not saved():
            raise ConnectorError(f"Google Contacts refused to keep the photo of {resource}")

    # --- undo ------------------------------------------------------------------------------

    def remove(self, domain: str, removals: Sequence[Removal]) -> Iterator[RemovalResult]:
        if domain != DOMAIN:
            return
        people = [r for r in removals if r.type == "contact" and r.native_id.startswith("people/")]
        labels_of = [r for r in removals if r.type == "contact" and r not in people]
        yield from self._remove_people(people)
        for removal in labels_of:
            yield self._remove_label(removal)
        for removal in removals:
            if removal.type == "address_book":
                yield RemovalResult(removal.usmp_id, RemovalOutcome.KEPT, ONE_LIST)
        self._remove_empty_labels()

    def _remove_people(self, removals: Sequence[Removal]) -> Iterator[RemovalResult]:
        for batch in _chunks(list(removals), _BATCH):
            current = self._get_people([r.native_id for r in batch], "clientData")
            ours = []
            for removal in batch:
                person = current.get(removal.native_id)
                if person is None:
                    yield RemovalResult(removal.usmp_id, RemovalOutcome.ALREADY_GONE)
                elif _marker(person.get("clientData")) != removal.usmp_id:
                    yield RemovalResult(removal.usmp_id, RemovalOutcome.KEPT, NOT_MARKED)
                else:
                    ours.append(removal)
            # The People API has no conditional delete; the core already checked each contact is
            # unchanged since it was verified, just before this.
            for group in _chunks(ours, _DELETE_BATCH):
                resources = [r.native_id for r in group]

                def gone(names: list[str] = resources) -> dict[str, Any] | None:
                    return {} if not self._get_people(names, "clientData") else None

                self._api.call("POST", "/people:batchDeleteContacts",
                               body={"resourceNames": resources}, recover=gone)  # fmt: skip
                for removal in group:
                    yield RemovalResult(removal.usmp_id, RemovalOutcome.REMOVED)

    def _remove_label(self, removal: Removal) -> RemovalResult:
        group = self._api.call("GET", f"/{removal.native_id}",
                               params={"groupFields": GROUP_FIELDS}, statuses=_GONE)  # fmt: skip
        if isinstance(group, int):
            return RemovalResult(removal.usmp_id, RemovalOutcome.ALREADY_GONE)
        if _marker(group.get("clientData")) != removal.usmp_id:
            return RemovalResult(removal.usmp_id, RemovalOutcome.KEPT, NOT_MARKED)
        # The label goes; its members stay (they are removed only as contacts of their own).
        self._api.call("DELETE", f"/{removal.native_id}", params={"deleteContacts": "false"},
                       statuses=_GONE)  # fmt: skip
        return RemovalResult(removal.usmp_id, RemovalOutcome.REMOVED)

    def _remove_empty_labels(self) -> None:
        """Remove category labels USMP made that no contact uses any more."""
        params = {"pageSize": 1000, "groupFields": GROUP_FIELDS}
        for group in self._api.pages("/contactGroups", params, key="contactGroups"):
            if not _client(group.get("clientData")).get(_LABEL_KEY):
                continue
            path = f"/{group['resourceName']}"
            # Ask for the members themselves: the member count can lag behind.
            now = self._api.call("GET", path, params={"maxMembers": 1, "groupFields": GROUP_FIELDS},
                                 statuses=_GONE)  # fmt: skip
            if isinstance(now, dict) and not now.get("memberResourceNames"):
                self._api.call("DELETE", path, params={"deleteContacts": "false"},
                               statuses=_GONE)  # fmt: skip

    # --- verification ----------------------------------------------------------------------

    def _get_people(self, resources: Sequence[str], fields: str) -> dict[str, dict[str, Any]]:
        found: dict[str, dict[str, Any]] = {}
        for batch in _chunks(list(resources), _BATCH):
            answer = self._api.call(
                "GET",
                "/people:batchGet",
                params={"resourceNames": list(batch), "personFields": fields},
            )
            for response in answer.get("responses", []):
                person = response.get("person")
                if person and response.get("httpStatusCode", 200) == 200:
                    found[str(person["resourceName"])] = person
        return found

    def read_back(self, domain: str, native_ids: Sequence[str]) -> Iterator[Item]:
        if domain != DOMAIN:
            return
        book = _book()
        if BOOK_ID in native_ids:
            yield book
        labels = _labels(self._api)
        people_ids = [n for n in native_ids if n.startswith("people/") and n != BOOK_ID]
        for person in self._get_people(people_ids, PERSON_FIELDS).values():
            yield _person_record(person, labels, book.usmp_id).item
        for resource in native_ids:
            label = labels.get(resource)
            if label is None or not label.marker:
                continue
            group = self._api.call(
                "GET",
                f"/{resource}",
                params={"maxMembers": _MAX_MEMBERS, "groupFields": GROUP_FIELDS},
            )
            members = self._get_people(group.get("memberResourceNames", []), "clientData")
            yield _group_contact(label, [_uid(p) for p in members.values()], book.usmp_id)


# --- Connector -----------------------------------------------------------------------------------


class GoogleContactsConnector(Connector):
    name = NAME
    display_name = "Google Contacts"
    description = "Google Contacts via the People API. Needs: pip install usmp-protocol[google]"
    config_keys: ClassVar[Mapping[str, str]] = {
        "account": "your Google account email, as used with `usmp auth google --contacts`",
    }
    #: Replaced in tests with a factory returning a fake session.
    session_for: ClassVar[Callable[[str, bool], Callable[[], Any]]] = staticmethod(
        lambda account, write: session_factory(account, write=write, contacts=True)
    )

    def capabilities(self) -> CapabilityManifest:
        return capabilities()

    def info(self) -> Any:
        info = super().info()
        return info if info.label else info.model_copy(update={"label": self.config.get("account")})

    def open_reader(self) -> Reader:
        session = type(self).session_for(self.require("account"), False)()
        return _ContactsReader(_PeopleApi(session, read_only=True))

    def expected_losses(self, items: Sequence[Item]) -> Iterator[LossRecord]:
        lookup = _member_lookup(str(i.payload["uid"]) for i in items if i.type == "contact")
        for item in items:
            if item.domain != DOMAIN or item.type != "contact":
                continue
            members = [lookup[u] for u in _strs(item.payload.get("members")) if u in lookup]
            yield from _plan_losses(item, members)

    def open_writer(self) -> Writer:
        session = type(self).session_for(self.require("account"), True)()
        return _ContactsWriter(_PeopleApi(session, read_only=False))


__all__ = ["GoogleContactsConnector"]
