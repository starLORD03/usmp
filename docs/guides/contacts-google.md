# Contacts: Google Contacts

The `google_contacts` connector reads and writes Google Contacts through Google's People API. As
a **source** it uses a session that refuses everything except reading, so your contacts cannot
be changed. As a **target** it adds new contacts and never changes the ones already there.

## Set up once

It uses the same OAuth client (`client_secret.json`) as [Google Calendar](google.md). Two extra
steps:

1. **Enable the People API** in the Google Cloud project of that OAuth client:
   [console.cloud.google.com/apis/library/people.googleapis.com](https://console.cloud.google.com/apis/library/people.googleapis.com)
   → **Enable**. If you forget, USMP stops with "the People API is not enabled in your Google
   Cloud project" and this link.
2. **Add the contacts scopes** to the OAuth consent screen (Data access → Add or remove scopes):
   `…/auth/contacts.readonly` and `…/auth/contacts`, plus `…/auth/userinfo.email`. While the app
   is in testing mode, only the test users you listed can sign in.

Then sign in for contacts:

```console
$ usmp auth google --client-secrets client_secret.json --contacts            # read only
$ usmp auth google --client-secrets client_secret.json --contacts --write    # also to write
✓ Signed in to Google Contacts as you@gmail.com (read and write).
  Use it as: google_contacts:account=you@gmail.com
```

The contacts sign-in is kept in your OS keychain **separately** from the calendar one, so signing
in for contacts never changes or replaces your calendar sign-in. Google asks again because
contacts is a new permission.

## Examples

```console
$ usmp migrate --from vcard:path=contacts.vcf --to google_contacts:account=you@gmail.com --domain contacts
$ usmp migrate --from google_contacts:account=you@gmail.com --to carddav:url=https://contacts.icloud.com,username=you@icloud.com --domain contacts
$ usmp undo usmp-contacts-….usmp     # remove exactly what that migration added
```

## How contacts look in Google

- Google has **one contacts list**, so every address book goes into it. The address book's own
  name and description are declared as losses before migrating, as for iCloud.
- **Categories become labels** of their own (a name already taken by a different label becomes
  `Work (2)`; the category still comes back as `Work`).
- A **group card** (Apple's groups, `kind: group`) becomes a label holding its members.
- Each contact is written in Google's own fields (names, emails with their types, phones as
  mobile, home fax and so on, addresses, birthday, anniversary, notes, website, chat, relations)
  so it looks right in Google Contacts.
- **Starred**, gender, custom fields and other Google-only details are kept when you read from
  Google, and written back when the contacts go into Google again, even after a trip through a
  `.vcf` file or iCloud. Google's older built-in labels (Friends, Family, Coworkers) and a few
  read-only details (skills, "file as") can't be set by apps; they are kept privately on the
  contact and come back whenever it is read.

## Nothing lost, even where Google is different

Some details have no exact place in Google: vCard types such as `cell,voice`, which email is
preferred, a second note, a group card's notes, another app's details. USMP writes Google's
nearest version, so the contact looks right, and also keeps the original value privately on the
contact (Google's `clientData`, which apps can store and Google Contacts doesn't show). Reading
the contact back, or moving it out of Google later, restores the original, **but only while
Google's version is unchanged**: if you edit that field in Google Contacts, your edit wins.

Photos are uploaded to Google. Google re-encodes them, so USMP also keeps the original photo
privately when it is small (up to about 6 KB); a larger photo is uploaded and declared as a loss,
because only Google's copy is kept. A photo given as a web link (not uploaded) is kept as a link.

## Undo

`usmp undo <backup>` removes the contacts and group labels that migration added, and nothing
else: contacts you added or changed since are kept, and so are labels still used by other
contacts. Labels USMP made for categories are removed once no contact uses them. The People API
has no conditional delete; USMP checks each contact is unchanged just before removing it.

## Limits to know

- Google limits how fast apps may write. USMP writes 200 contacts per request and waits when
  Google says so; very large address books can take a few minutes.
- Right after writing, Google's contact list can take a moment to show the new contacts. If a
  migration is interrupted at exactly that moment, run it again: contacts are recognised by
  USMP's mark, never written twice.
- An address's one-line form, which Google builds from its parts, is not kept separately.

## Manual end-to-end checklist

CI tests the connector against a simulated People API. Before a release, check with a real test
account (never your only copy):

```console
$ python -m usmp.testing.synthetic_contacts test-contacts.vcf --contacts 50
$ usmp migrate --from vcard:path=test-contacts.vcf --to google_contacts:account=you@gmail.com --domain contacts --dry-run
$ usmp migrate --from vcard:path=test-contacts.vcf --to google_contacts:account=you@gmail.com --domain contacts
$ usmp migrate --from google_contacts:account=you@gmail.com --to vcard:path=back.vcf --domain contacts
$ usmp undo <the backup the second command printed>
```

- [ ] Without the People API enabled, the error names it and links to the console.
- [ ] The dry run lists only the address book's name as a loss.
- [ ] Writing: 0 mismatch, 0 missing; the contacts, labels and photos look right in Google
      Contacts.
- [ ] Reading back to `back.vcf`: the 50 contacts match `test-contacts.vcf`.
- [ ] Running the same migration again writes nothing.
- [ ] Editing a phone number in Google Contacts and reading again shows the edit.
- [ ] Undo removes exactly the 50 contacts and the group labels, and leaves your own contacts.
- [ ] `usmp auth google` (calendar) still works afterwards.
