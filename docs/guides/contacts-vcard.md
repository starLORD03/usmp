# Contacts: vCard files

The `vcard` connector reads and writes contacts as `.vcf` files: what Apple Contacts, Google
Contacts, Outlook and Android export and import. It is the first connector for the contacts
domain ([spec](https://github.com/starLORD03/usmp/blob/main/spec/domains/contacts.md)). For
iCloud, Nextcloud and Fastmail directly, see [CardDAV](contacts-carddav.md); Google Contacts is
next on the [roadmap](../plan/ROADMAP.md).

## Get your contacts out

| App | How |
|---|---|
| Apple Contacts (Mac) | Select all contacts → File → Export → Export vCard… |
| iCloud.com | Contacts → select all → ⚙ → Export vCard… |
| Google Contacts | Export → **vCard (for iOS Contacts)** |
| Outlook | Save each contact as a vCard, or export from Outlook.com as CSV (not supported yet) |

## Examples

```console
# Check an export: back it up and verify a copy, without touching the original
$ usmp migrate --from vcard:path=~/Downloads/contacts.vcf --to vcard:path=checked/

# Several files at once: each .vcf file is one address book, named after the file
$ usmp migrate --from vcard:path=exports/ --to vcard:path=out/

# Only one address book from a folder of exports
$ usmp migrate --from vcard:path=exports/ --to vcard:path=out/ --calendar Family
```

`--calendar` chooses address books by name for now (a clearer `--collection` is planned).
`--since` and `--until` do not apply to contacts.

The files USMP writes use **vCard 3.0**, the version every contacts app imports. Double-click
one, or use the app's import, to load it into Apple Contacts, Google Contacts or Outlook.

## What is kept

USMP reads vCard 2.1, 3.0 and 4.0. Names, organisations, titles, emails, phones, postal
addresses, web pages, chat accounts, birthdays (also without a year), anniversaries, notes,
labels and groups, photos, related people and Apple's custom labels (`Gym buddy`) all map to the
contacts model, so they can go to any other contacts service.

Everything else on a card, such as Apple's social profiles, phonetic names or `GENDER`, is not
dropped: USMP keeps it with the contact, exactly as written, and writes it back into vCard files.
A service that has no place for it will list it as a loss before you migrate.

Reported as **declared losses** (shown before you migrate):

| What | Why |
|---|---|
| An address book's description | A `.vcf` file has nowhere to keep it |
| An address book name that isn't a safe file name (`Work/Home`) | The file is named `Work-Home.vcf` instead |
| Details of a value such as its language (`LANGUAGE`, `PID`, `ALTID`) | The contacts model has no place for them; the original card is in the backup |
| A card without a UID | One is made from the card's contents, so it stays the same each time |

Running the same migration again writes nothing new, and USMP never overwrites an existing file.
`usmp undo <backup>` takes out the cards a migration wrote (unless you changed them since) and
deletes a file it created once it holds nothing else.

## Make a test address book

```console
$ python -m usmp.testing.synthetic_contacts test-contacts.vcf --contacts 1000
```

It writes 1,000 made-up contacts with tricky data: accents and other scripts, several emails and
phones, multi-line addresses, commas and semicolons, birthdays without a year, groups and photos.
