# USMP Domain: Contacts (`contacts`, schema version 1)

| | |
|---|---|
| Status | **Draft** (Phase 4) |
| Schemas | [`address_book.schema.json`](../schemas/domains/contacts/v1/address_book.schema.json), [`contact.schema.json`](../schemas/domains/contacts/v1/contact.schema.json) |
| Based on | [RFC 9553 JSContact](https://www.rfc-editor.org/rfc/rfc9553), [RFC 6350 vCard 4.0](https://www.rfc-editor.org/rfc/rfc6350), [RFC 2426 vCard 3.0](https://www.rfc-editor.org/rfc/rfc2426) |

Key words follow [RFC 2119](https://www.rfc-editor.org/rfc/rfc2119), as in the [core spec](../usmp-spec.md).

## 1. Item types

| Type | Meaning | `parent` |
|---|---|---|
| `address_book` | A collection of contacts. | none |
| `contact` | One card: a person, an organisation, a place, or a group of other contacts. | the address book's `usmp_id` |

## 2. `address_book` fields

| Field | Type | Notes |
|---|---|---|
| `name` | string, required | Display name. |
| `description` | string | |

## 3. `contact` fields

| Field | Type | Notes |
|---|---|---|
| `uid` | string, required | vCard `UID`. Stays the same wherever the card goes. |
| `kind` | `individual` (default) · `group` · `org` · `location` | vCard 4.0 `KIND`. |
| `full_name` | string | The name as shown (`FN`). |
| `name` | `{prefixes?, given?, additional?, family?, suffixes?}` | The parts of the name (`N`). `additional` holds middle names. A part may hold several names separated by commas (`Ann,Marie`). |
| `nicknames` | list of strings | |
| `organizations` | list of `{name?, units?}` | `ORG`. `units` are departments, largest first. |
| `titles` | list of strings | Job titles (`TITLE`). |
| `roles` | list of strings | `ROLE` |
| `emails` | list of `{address, types?, pref?, label?}` | |
| `phones` | list of `{number, types?, pref?, label?}` | |
| `addresses` | list of `{po_box?, extended?, street?, locality?, region?, postal_code?, country?, types?, pref?, label?}` | `ADR`. `street` may hold several lines. |
| `urls` | list of `{uri, types?, pref?, label?, service?}` | Web pages (`URL`). |
| `online_services` | list of `{uri, types?, pref?, label?, service?}` | Chat and other services (`IMPP`). `service` names it, e.g. `Skype`. |
| `birthday` | `YYYY-MM-DD`, or `--MM-DD` when the year is not known | |
| `anniversary` | same form as `birthday` | |
| `notes` | list of strings | |
| `categories` | list of strings | Labels or groups the contact belongs to. |
| `photo` | URI | A link to the photo, or the photo itself as a `data:` URI. |
| `related` | list of `{value, types?}` | Someone related to the contact (`RELATED`): a name, or a link to their card. `types` e.g. `spouse`, `child`. |
| `members` | list of URIs | Only for `kind: group`: the members' UIDs, e.g. `urn:uuid:…`. |
| `provider_data` | object: connector or format name → object | Provider-specific details with no place in the model (§5), so the card can be restored exactly on the same provider. Values are opaque JSON. |

In each entry, `types` are lower-case vCard `TYPE` tokens (`home`, `work`, `cell`, `voice`, `fax`,
…), `pref` is the preference from 1 (most preferred) to 100, and `label` is a custom label such as
Apple's `X-ABLabel`.

Revision timestamps (`REV`) and the producing app (`PRODID`) are deliberately **not** part of the
model: every target sets its own, so they could never be verified.

## 4. Canonical form

To make content hashes comparable across providers (core spec §4), payloads MUST be in canonical
form. The reference implementation's `usmp.domains.contacts.canonicalize()` produces it:

1. Fields that are absent, `null`, empty strings, empty lists or equal to their default are
   **omitted**, as are a `name`, organisation or address with no parts.
2. Strings are trimmed; blank entries of string lists are removed.
3. `types` are lower-case, sorted and de-duplicated. `categories` are sorted and de-duplicated.
4. Every other list keeps its order: people care which email or phone comes first.
5. `provider_data` is sorted by name, with empty entries removed.

Implementations MUST reject items of this domain whose payload is invalid or not canonical.

## 5. Mapping notes for connectors

* **vCard versions.** Readers SHOULD accept vCard 2.1, 3.0 and 4.0. The reference writers produce
  vCard 3.0, the version Apple Contacts, iCloud and Google Contacts all import, and use these
  extensions where 3.0 has no property: `X-ANNIVERSARY`, `X-ADDRESSBOOKSERVER-KIND:group` and
  `X-ADDRESSBOOKSERVER-MEMBER` (Apple's groups), `X-ABShowAs:COMPANY` for `kind: org`, and
  `KIND:location`. Readers MUST also accept the 4.0 properties `KIND`, `MEMBER`, `ANNIVERSARY`
  and `RELATED`.
* **Preference.** 3.0 `TYPE=pref` and 4.0 `PREF=1` are `pref: 1`. 3.0 writers write other
  preferences as a `PREF=n` parameter.
* **Labels.** A property in a group with an `X-ABLabel` (`item1.EMAIL` and `item1.X-ABLabel`)
  gets that label, kept exactly (Apple's built-in labels look like `_$!<Other>!$_`).
* **Phones.** A `tel:` URI is read as the number without `tel:`. For emails, the 3.0 type
  `internet` is implied and not kept; writers add it.
* **Birthdays without a year.** `--MMDD`, `--MM-DD` and Apple's `X-APPLE-OMIT-YEAR` are read as
  `--MM-DD`. A date-time, or a value that is not a valid date, is kept exactly as written, as in
  the next point.
* **Photos.** Embedded photos (3.0 `ENCODING=b`, 4.0 `data:` URIs) become a `data:` URI; linked
  photos keep their URI.
* **Properties the model has no field for** (Apple's `X-ABADR`, `X-SOCIALPROFILE`, `GENDER`,
  `X-PHONETIC-FIRST-NAME`, a second `FN`, …) MUST NOT be dropped. vCard readers keep each one,
  exactly as written (unfolded), in `provider_data.vcard.properties`, and vCard writers write
  them back as they were. A target that cannot store them declares the loss on import.
* **Parameters the model cannot hold** on a mapped property (`LANGUAGE`, `PID`, `ALTID`, a 4.0
  `LABEL` on `ADR`, …) MUST be reported as `value_converted` losses at export. The original card
  is kept in the bundle's `raw/` entry.
* Details from another provider's `provider_data` entry are written by vCard writers as
  `X-USMP-PROVIDER-DATA`, the base64 of the canonical JSON, and read back from it.
* **Cards without a UID** are given one, derived from the card's contents so the same card
  always gets the same UID, and the reader declares a `value_converted` loss on `uid` (severity
  `info`).
* **Marking written items (core §8.1).** vCard writers add `X-USMP-ID:<usmp_id>` to each card,
  and `X-USMP-ADDRESSBOOK-ID:<usmp_id>` naming the address book it was written into. Readers
  MUST NOT put these markers into the payload or `provider_data`.
* **Files.** A `.vcf` file is one address book named after the file. Writers name a new file
  after the address book, exactly when the name is a safe file name; otherwise a cleaned-up name
  is used and declared as a `value_converted` loss on `name` (severity `info`). A file cannot
  hold an address book's `description`, so `vcard` connectors do not list it as writable and the
  loss is declared before migrating.
* **CardDAV (RFC 6352).** An address-book collection is an `address_book` item: `name` ↔
  `DAV:displayname`, `description` ↔ `CARDDAV:addressbook-description`. Each card resource is one
  `contact`, written with `If-None-Match: *` so nothing is overwritten. Writers mark address books
  they create with the WebDAV property `{https://github.com/starLORD03/usmp}usmp-id` where the
  server allows it, and set `X-USMP-ADDRESSBOOK-ID` on cards only in address books they created.
  Collections the server generates and no user owns (Nextcloud's `z-server-generated--system`)
  are not read. A server that allows only one address book (iCloud) gets every address book
  merged into it; the writer declares losses on the address book's `name` and
  `description` before migrating.

* **Google Contacts (People API).** The account's contacts are one `address_book` (native id
  `people/me`), so its `name` and `description` are not writable. A person is a `contact` (native
  id its `resourceName`); `names` ↔ `name`/`full_name` (`unstructuredName`), `nicknames`,
  `organizations` ↔ `organizations`/`titles`/`roles` (`department`, `title`, `jobDescription`),
  `emailAddresses`, `phoneNumbers` (vCard types ↔ Google's: `cell` ↔ `mobile`, `fax,home` ↔
  `homeFax`, …; any other type that is a lower-case token is a type, anything else a `label`),
  `addresses`, `urls`, `imClients` ↔ `online_services` (`protocol:username`), `birthdays`, the
  first exact `anniversary` event, `biographies` ↔ `notes`, `relations` ↔ `related`. The user's
  labels are `categories`; a `kind: group` card is a label of its own whose members are the
  people in it. Membership of Google's system labels other than My Contacts goes into
  `provider_data.google.memberships`; writers set only Starred, the one apps may set. Google has no UID:
  readers use the `resourceName`, and writers keep the contact's `uid` in `clientData`.
* People fields with no place in the model (`genders`, `userDefined`, `occupations`, other
  `events`, membership of Starred, other apps' `clientData`, …) go into `provider_data.google`,
  as Google returns them without what Google adds itself (`metadata`, `formattedType`, …). So does
  any mapped field the mapping would not give back exactly (a phonetic name, a relation type that
  is not a token, a one-line address). Writers restore them, so Google → anywhere → Google is
  exact; fields Google does not accept from apps (`skills`, `fileAses`) are kept as originals.
* **Keeping originals (Google).** Where the People fields written for a contact would not read
  back as the canonical value, writers also keep the canonical value in the contact's
  `clientData` (`usmp.f.<field>.<n>`, JSON in chunks of 1,000 characters) with a fingerprint of the
  field as Google shows it (`usmp.h.<field>`: the first 16 hex digits of the SHA-256 of its
  canonical JSON). Readers restore a kept value only while the fingerprint still matches, so an
  edit made in Google wins. A value longer than 8,000 characters is not kept and is declared as a
  `value_converted` loss before migrating. Uploaded photos are fingerprinted by the link Google
  gives the uploaded copy. Writers mark contacts and group labels with `usmp_id` and category
  labels they create with `usmp_label` in `clientData`; readers MUST NOT put these into the
  payload or `provider_data`.

## 6. Selecting contacts

How a selection (core spec §8.2) applies to contacts items:

* **Address books.** With `collections`, only address books whose `name` matches one of them
  (ignoring case) are kept, with their contacts; a name that matches no address book is an error.
* **Dates.** Contacts have no dates. A selection with `since` or `until` is an error.

## 7. Data warnings

Tools SHOULD warn (core spec §8, step 3), without changing anything, about:

* a contact (other than a group) with no name, organisation, email or phone;
* two cards with the same `uid` in one address book (some services keep only one);
* a photo larger than about 750 KB (1,000,000 characters as a `data:` URI), which some services
  refuse.

A warning carries the contact's `usmp_id`, the field, a plain description, and its `uid` as a
hint, never its name, addresses or numbers.
