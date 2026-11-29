"""A synthetic test address book: realistic, varied and fully deterministic.

Used for the release test (1,000 contacts along every supported path) and for manual checks
against real accounts::

    python -m usmp.testing.synthetic_contacts test-contacts.vcf --contacts 1000

Every contact is synthetic: names are made up, addresses use ``example.com`` and phone numbers
the reserved 555-01xx range.
"""

import argparse
import base64
import random
from pathlib import Path
from typing import Any

from usmp.core.models import Item
from usmp.domains.contacts import address_book_item, contact_item

GIVEN = ["Zoë", "Sam", "Amélie", "José", "Søren", "Aiko", "Priya", "Liam", "Fatima", "Олег",
         "李", "Chloé", "Mateus", "Ngozi", "Ana-María"]  # fmt: skip
FAMILY = ["García", "O'Brien", "Müller", "Nakamura", "Sharma", "Smith-Jones", "Nguyen", "Ødegaard",
          "王", "van der Berg", "Kowalski", "Иванов", "Dubois", "Okafor"]  # fmt: skip
COMPANIES = ["Acme, Inc.", "Globex; Ltd", "Initech", "Umbrella \\ Corp", "株式会社テスト",
             "Café Ltd"]  # fmt: skip
UNITS = [[], ["Engineering"], ["Sales", "EMEA"], ["R&D"]]
TITLES = ["Engineer", "Head of Sales", "CEO", "Designer", "Dentist"]
LABELS = ["_$!<Other>!$_", "Gym buddy", "School, class 3"]
NOTES = [
    "Met at the conference.\nLikes coffee; hates tea.",
    "Commas, semicolons; and a backslash \\ here",
    "🎉 Birthday party every year",
    "Allergic to peanuts",
]
CATEGORIES = ["Family", "Friends", "Work", "Book club", "VIP"]
STREETS = ["1 Main St", "12 Rue de la Paix\nApt 4", "Hauptstraße 5", "2-3 Chome, Shibuya"]
CITIES = [
    ("Springfield", "IL", "62701", "USA"),
    ("Paris", None, "75002", "France"),
    ("Berlin", None, "10115", "Germany"),
    ("東京", "東京都", "150-0002", "Japan"),
]
# A 1x1 PNG: enough to check that photos survive.
PHOTO = (
    "data:image/png;base64,"
    + base64.b64encode(
        bytes.fromhex(
            "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
            "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082"
        )
    ).decode()
)


def _contact(rng: random.Random, n: int) -> dict[str, Any]:
    given, family = rng.choice(GIVEN), rng.choice(FAMILY)
    payload: dict[str, Any] = {
        "uid": f"synthetic-contact-{n:05d}@example.com",
        "full_name": f"{given} {family}",
        "name": {"given": given, "family": family},
    }
    if rng.random() < 0.2:
        payload["name"]["additional"] = "Ann,Marie"
    if rng.random() < 0.1:
        payload["name"]["prefixes"] = "Dr."
    emails = [{"address": f"person{n}@example.com", "types": ["home"], "pref": 1}]
    if rng.random() < 0.5:
        emails.append({"address": f"person{n}@work.example.com", "types": ["work"]})
    if rng.random() < 0.15:
        emails.append({"address": f"p{n}@other.example.com", "label": rng.choice(LABELS)})
    payload["emails"] = emails
    payload["phones"] = [
        {"number": f"+1 555 01{n % 100:02d}", "types": rng.choice([["cell"], ["cell", "voice"]])}
    ]
    if rng.random() < 0.3:
        payload["phones"].append({"number": f"+44 20 7946 0{n % 1000:03d}", "types": ["work"]})
    if rng.random() < 0.5:
        city, region, code, country = rng.choice(CITIES)
        address = {"street": rng.choice(STREETS), "locality": city, "postal_code": code,
                   "country": country, "types": [rng.choice(["home", "work"])]}  # fmt: skip
        if region:
            address["region"] = region
        payload["addresses"] = [address]
    if rng.random() < 0.4:
        org = {"name": rng.choice(COMPANIES), "units": rng.choice(UNITS)}
        payload["organizations"] = [org]
        payload["titles"] = [rng.choice(TITLES)]
    if rng.random() < 0.5:
        month, day = rng.randint(1, 12), rng.randint(1, 28)
        year = rng.choice([None, rng.randint(1940, 2010)])
        payload["birthday"] = (
            f"{year}-{month:02d}-{day:02d}" if year else f"--{month:02d}-{day:02d}"
        )
    if rng.random() < 0.1:
        payload["anniversary"] = f"20{rng.randint(0, 24):02d}-06-{rng.randint(1, 28):02d}"
    if rng.random() < 0.3:
        payload["notes"] = [rng.choice(NOTES)]
    if rng.random() < 0.4:
        payload["categories"] = rng.sample(CATEGORIES, rng.randint(1, 2))
    if rng.random() < 0.2:
        payload["nicknames"] = [given[:3]]
    if rng.random() < 0.15:
        payload["urls"] = [{"uri": f"https://example.com/people/{n}?a=1,b=2", "pref": 1}]
    if rng.random() < 0.1:
        payload["online_services"] = [
            {"uri": f"xmpp:person{n}@chat.example.com", "service": "Jabber", "types": ["home"]}
        ]
    if rng.random() < 0.05:
        payload["photo"] = PHOTO
    if rng.random() < 0.05:
        payload["related"] = [{"value": rng.choice(GIVEN), "types": ["spouse"]}]
    return payload


def contacts_items(count: int = 1000, *, seed: int = 2026) -> list[Item]:
    """An address book item followed by ``count`` contacts (one in fifty is a group)."""
    rng = random.Random(seed)  # noqa: S311 - test data, not security
    book = address_book_item("synthetic", "book", {"name": "USMP test contacts"})
    items = [book]
    for n in range(count):
        if n % 50 == 49:
            members = [f"urn:uuid:synthetic-contact-{m:05d}@example.com" for m in range(n - 3, n)]
            payload: dict[str, Any] = {
                "uid": f"synthetic-group-{n:05d}@example.com",
                "kind": "group",
                "full_name": f"Group {n // 50}",
                "members": members,
            }
        else:
            payload = _contact(rng, n)
        items.append(contact_item("synthetic", str(n), payload, parent=book.usmp_id))
    return items


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Write a synthetic test address book as .vcf")
    parser.add_argument("path", type=Path, help="file to create, e.g. test-contacts.vcf")
    parser.add_argument("--contacts", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=2026)
    args = parser.parse_args(argv)
    from usmp.connectors._vcard import build_vcard

    if args.path.exists():
        parser.error(f"{args.path} already exists")
    items = contacts_items(args.contacts, seed=args.seed)
    args.path.write_text(
        "".join(build_vcard(i.payload) for i in items if i.type == "contact"),
        encoding="utf-8",
        newline="",
    )
    print(f"Wrote {len(items) - 1} contacts to {args.path}")


if __name__ == "__main__":  # pragma: no cover
    main()
