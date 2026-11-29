"""Odd contacts worth showing before a migration (spec ``contacts.md`` §7).

USMP migrates them exactly as they are, but says so in the preview and the report so the person
can fix them at either end. Warnings never quote names, addresses or numbers: the hint is the
card's UID, which apps use to find a card but which does not describe the person.
"""

from collections import defaultdict
from collections.abc import Iterable

from usmp.core.models import DataWarning, Item

LARGE_PHOTO = 1_000_000
"""A photo bigger than this many characters (about 750 KB) may be refused by some services."""

_IDENTIFYING = ("full_name", "name", "organizations", "emails", "phones")


def _hint(item: Item) -> str:
    uid = str(item.payload.get("uid", ""))
    return f"UID {uid[:60]}{'…' if len(uid) > 60 else ''}"


def warnings(items: Iterable[Item]) -> list[DataWarning]:
    """Contacts with nothing to recognise them by, shared UIDs and very large photos."""
    found = []
    by_uid: dict[tuple[str | None, str], list[Item]] = defaultdict(list)
    for item in items:
        if item.type != "contact":
            continue
        payload = item.payload
        by_uid[(item.parent, str(payload.get("uid")))].append(item)
        if payload.get("kind", "individual") != "group" and not any(
            payload.get(k) for k in _IDENTIFYING
        ):
            found.append(
                DataWarning(
                    usmp_id=item.usmp_id,
                    field="full_name",
                    detail="has no name, organisation, email or phone",
                    hint=_hint(item),
                )
            )
        if len(str(payload.get("photo", ""))) > LARGE_PHOTO:
            found.append(
                DataWarning(
                    usmp_id=item.usmp_id,
                    field="photo",
                    detail="has a very large photo that some services may refuse",
                    hint=_hint(item),
                )
            )
    for members in by_uid.values():
        for item in members[1:]:
            found.append(
                DataWarning(
                    usmp_id=item.usmp_id,
                    field="uid",
                    detail=f"shares its UID with {len(members) - 1} other card(s) in the same "
                    "address book; some services keep only one",
                    hint=_hint(item),
                )
            )
    return found
