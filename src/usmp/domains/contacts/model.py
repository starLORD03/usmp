"""The contacts domain, ``usmp.contacts`` schema version 1.

Aligned with JSContact (RFC 9553) and vCard 4.0 / 3.0 (RFC 6350, RFC 2426). See
``spec/domains/contacts.md``.

Two item types:

* ``address_book``: a collection of contacts.
* ``contact``: one card: a person, an organisation, a place, or a group of other contacts.

Payloads must be in **canonical form** (see :func:`usmp.domains.contacts.canonicalize`) so that
the same contact read from two providers hashes the same. Canonical form omits absent and default
values and empty entries, trims text, lower-cases type tokens and sorts sets. Lists whose order
means something to people (emails, phones, addresses, …) keep their order.
"""

import re
from datetime import date
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    field_validator,
    model_validator,
)

DOMAIN = "contacts"
SCHEMA_VERSION = 1

_FULL_DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_NO_YEAR = re.compile(r"^--(\d{2})-(\d{2})$")
_TYPE = re.compile(r'^[^\s;:,"]+$')


# --- Normalisers -------------------------------------------------------------------------------


def _blank_to_none(value: Any) -> Any:
    if isinstance(value, str):
        value = value.strip()
        return value or None
    return value


def _strip(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("must not be blank")
    return value


def _partial_date(value: str) -> str:
    """``YYYY-MM-DD``, or ``--MM-DD`` when the year is not known."""
    value = value.strip()
    if match := _FULL_DATE.fullmatch(value):
        date(int(match[1]), int(match[2]), int(match[3]))
    elif match := _NO_YEAR.fullmatch(value):
        date(2000, int(match[1]), int(match[2]))  # a leap year, so 29 February is valid
    else:
        raise ValueError(f"{value!r} must be a date (YYYY-MM-DD) or a day of the year (--MM-DD)")
    return value


def _type_tokens(values: list[str]) -> list[str]:
    tokens = set()
    for value in values:
        token = value.strip().lower()
        if not _TYPE.fullmatch(token):
            raise ValueError(f"{value!r} is not a type such as home, work or cell")
        tokens.add(token)
    return sorted(tokens)


def _texts(values: list[str]) -> list[str]:
    return [v for v in (s.strip() for s in values) if v]


def _sorted_texts(values: list[str]) -> list[str]:
    return sorted(set(_texts(values)))


Text = Annotated[str | None, BeforeValidator(_blank_to_none)]
NonBlank = Annotated[str, AfterValidator(_strip)]
PartialDate = Annotated[
    str,
    AfterValidator(_partial_date),
    Field(description="`YYYY-MM-DD`, or `--MM-DD` when the year is not known."),
]
Types = Annotated[list[str], AfterValidator(_type_tokens)]
Texts = Annotated[list[str], AfterValidator(_texts)]
SortedTexts = Annotated[list[str], AfterValidator(_sorted_texts)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    def is_empty(self) -> bool:
        return not self.model_dump(exclude_defaults=True)


# --- Item types --------------------------------------------------------------------------------


class AddressBook(_Model):
    """A collection of contacts."""

    name: str = Field(min_length=1)
    description: Text = None


class Name(_Model):
    """The parts of a name (vCard `N`)."""

    prefixes: Text = None
    given: Text = None
    additional: Text = Field(default=None, description="Middle names.")
    family: Text = None
    suffixes: Text = None


class Organization(_Model):
    name: Text = None
    units: Texts = Field(default_factory=list, description="Departments, largest first.")


class _Entry(_Model):
    types: Types = Field(
        default_factory=list,
        description="Lower-case vCard `TYPE` tokens, e.g. `home`, `work`, `cell`, `fax`.",
    )
    pref: int | None = Field(
        default=None, ge=1, le=100, description="Preference, 1 is most preferred (vCard `PREF`)."
    )
    label: Text = Field(default=None, description="A custom label, e.g. Apple's `X-ABLabel`.")


class Email(_Entry):
    address: NonBlank


class Phone(_Entry):
    number: NonBlank


class Address(_Entry):
    """A postal address (vCard `ADR`). `street` may hold several lines."""

    po_box: Text = None
    extended: Text = Field(default=None, description="Apartment, suite, building.")
    street: Text = None
    locality: Text = None
    region: Text = None
    postal_code: Text = None
    country: Text = None

    def is_empty(self) -> bool:
        """An address with no parts holds nothing, whatever its types or label say."""
        parts = ("po_box", "extended", "street", "locality", "region", "postal_code", "country")
        return all(getattr(self, p) is None for p in parts)


class Link(_Entry):
    """A web page (vCard `URL`) or an online service such as chat (vCard `IMPP`)."""

    uri: NonBlank
    service: Text = Field(default=None, description="e.g. `Skype` (Apple's `X-SERVICE-TYPE`).")


class Related(_Model):
    """Someone related to the contact (vCard `RELATED`): a name, or a link to their card."""

    value: NonBlank
    types: Types = Field(default_factory=list, description="e.g. `spouse`, `child`, `friend`.")


ProviderName = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]*$")]


def _drop_empty(values: list[Any]) -> list[Any]:
    return [v for v in values if not v.is_empty()]


class Contact(_Model):
    """One contact card."""

    uid: NonBlank = Field(description="vCard UID; stays the same wherever the card goes.")
    kind: Literal["individual", "group", "org", "location"] = "individual"
    full_name: Text = Field(default=None, description="The name as shown (vCard `FN`).")
    name: Name | None = None
    nicknames: Texts = Field(default_factory=list)
    organizations: Annotated[list[Organization], AfterValidator(_drop_empty)] = Field(
        default_factory=list
    )
    titles: Texts = Field(default_factory=list, description="Job titles (vCard `TITLE`).")
    roles: Texts = Field(default_factory=list, description="Roles (vCard `ROLE`).")
    emails: list[Email] = Field(default_factory=list)
    phones: list[Phone] = Field(default_factory=list)
    addresses: Annotated[list[Address], AfterValidator(_drop_empty)] = Field(default_factory=list)
    urls: list[Link] = Field(default_factory=list)
    online_services: list[Link] = Field(default_factory=list, description="vCard `IMPP`.")
    birthday: PartialDate | None = None
    anniversary: PartialDate | None = None
    notes: Texts = Field(default_factory=list)
    categories: SortedTexts = Field(
        default_factory=list, description="Labels or groups the contact belongs to."
    )
    photo: Text = Field(
        default=None,
        description="A link to the photo, or the photo itself as a `data:` URI.",
    )
    related: list[Related] = Field(default_factory=list)
    members: Texts = Field(
        default_factory=list,
        description="For a group: the members' UIDs as URIs, e.g. `urn:uuid:…`.",
    )
    provider_data: dict[ProviderName, dict[str, JsonValue]] = Field(
        default_factory=dict,
        description="Provider-specific details with no place in the model, keyed by connector "
        "or format name, so the card can be restored exactly on the same provider.",
    )

    @field_validator("name")
    @classmethod
    def _drop_empty_name(cls, value: Name | None) -> Name | None:
        return None if value is None or value.is_empty() else value

    @field_validator("provider_data")
    @classmethod
    def _drop_empty_providers(
        cls, value: dict[str, dict[str, JsonValue]]
    ) -> dict[str, dict[str, JsonValue]]:
        return {k: v for k, v in sorted(value.items()) if v}

    @model_validator(mode="after")
    def _members_need_a_group(self) -> "Contact":
        if self.members and self.kind != "group":
            raise ValueError("only a group (kind: group) can have members")
        return self


ITEM_TYPES: dict[str, type[_Model]] = {"address_book": AddressBook, "contact": Contact}
