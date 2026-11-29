# Contacts: iCloud, Nextcloud, Fastmail (CardDAV)

The `carddav` connector reads and writes contacts on any CardDAV server. As a **source** it uses a
client that refuses every request that could change data, so your old address book cannot be
modified. As a **target** it creates new address books and never overwrites existing contacts.

## Store your password once

Passwords are never typed on the command line. Store yours in the OS keychain:

```console
$ usmp auth set carddav you@icloud.com@https://contacts.icloud.com
Password: ********
```

The account is `<username>@<url>`, exactly as in the connector options. This is a separate entry
from the one for calendars (`usmp auth set caldav …`), because the address is different.
Alternatively, put the password in an environment variable and pass `password_env=VAR_NAME`.

!!! note "iCloud needs an app-specific password"
    Create one at [account.apple.com](https://account.apple.com) → Sign-In and Security →
    App-Specific Passwords. Your normal Apple ID password will be refused. The same
    app-specific password works for calendars and contacts.

## Servers

| Service | `url` | `username` |
|---|---|---|
| iCloud | `https://contacts.icloud.com` | your Apple ID email |
| Nextcloud | `https://cloud.example.com/remote.php/dav` | your Nextcloud user |
| Fastmail | `https://carddav.fastmail.com/` | your Fastmail email |
| Radicale | `http://localhost:5232/` | your Radicale user |

The server's base address is enough: USMP finds your address books from it. Addresses must start
with `https://`; `http://` works only for this computer, or with `allow_http=yes` for a server on
your own network (as for [CalDAV](caldav.md#servers)).

## Examples

```console
# Preview moving a .vcf export into iCloud
$ usmp migrate --from vcard:path=google-contacts.vcf \
    --to carddav:url=https://contacts.icloud.com,username=you@icloud.com --dry-run

# Back up all Nextcloud address books to .vcf files
$ usmp migrate --from carddav:url=https://cloud.example.com/remote.php/dav,username=me \
    --to vcard:path=backup/

# Put everything into one existing (or new) address book called "Family"
$ usmp migrate --from vcard:path=exports/ \
    --to carddav:url=https://cloud.example.com/remote.php/dav,username=me,addressbook=Family

# Undo: remove only what that migration created
$ usmp undo usmp-contacts-….usmp
```

`addressbook=` on a source reads only that address book.

## iCloud has one address book

iCloud keeps all your contacts in a single address book and does not let apps create another.
When moving into iCloud, every address book you bring is **merged into that one**, and the
preview says so before anything is written ("this server has only one address book, so
everything was merged into it"). Groups are kept as iCloud groups, so you can still tell which
contacts came from where by putting each source address book's contacts in a group in the source
app first.

Contacts already in iCloud are never touched. If a contact with the same UID is already there,
the migration stops before writing it rather than overwrite it.

## What is kept

The same as for [vCard files](contacts-vcard.md#what-is-kept): every field of the contacts model,
plus anything else on a card exactly as written. Cards are uploaded as **vCard 3.0**, which iCloud
requires. Groups use Apple's form (`X-ADDRESSBOOKSERVER-KIND:group`), which iCloud, Nextcloud and
Fastmail all understand.

Reported as **declared losses** (shown before you migrate):

| What | Why |
|---|---|
| The address book's name and description, going into iCloud | iCloud has one address book; everything is merged into it |
| An address book's name, when one with that name already exists | A new one is created as `Work (2)` |
| An address book's name and description, with `addressbook=` | The existing address book keeps its own |
| An address book's description, if the server refuses it | Rare; shown in the report |

Nextcloud's built-in list of all users on the server (`z-server-generated--system`) is not one of
your address books and is never read.

## Large address books and busy servers

Contacts are uploaded four at a time; set `workers` (1 to 16) to change that. When a server is
busy or a connection drops, USMP waits and tries again, as for [CalDAV](caldav.md#large-calendars-and-busy-servers).
An interrupted migration finishes with `usmp migrate --resume <backup>`, and running the same
migration again writes nothing twice.

## Manual end-to-end checklist

CI tests the connector against a Radicale server on every change, including a 1,000-contact
address book. Before a release, also check real accounts (with test data, never your only copy):

- [ ] **iCloud → .vcf:** `usmp migrate --from carddav:url=https://contacts.icloud.com,username=… --to vcard:path=out/` is verified.
- [ ] **.vcf → iCloud:** a test address book (`python -m usmp.testing.synthetic_contacts test-contacts.vcf --contacts 50`)
      migrates with 0 mismatch and 0 missing; the preview shows the merge into iCloud's address book.
- [ ] The contacts, a group and a photo look right in the Contacts app on a Mac or iPhone.
- [ ] Running the same migration again writes nothing.
- [ ] `usmp undo <backup>` removes exactly the test contacts and nothing else.
- [ ] A wrong password gives "sign-in failed … app-specific password".
- [ ] **Nextcloud:** the same, plus a new address book appears in the Contacts app with its
      description.
