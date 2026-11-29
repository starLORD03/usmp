# Limitations

USMP never drops anything silently. Whatever can't be carried over is listed in the preview
**before** anything is written, and listed again in the report as a *declared loss*. This page
collects those cases, plus what USMP doesn't do yet, so you can decide before you start.

!!! tip "Your data is never at risk"
    The source is only read, never changed. Every run first saves a full backup (the `.usmp`
    file), including the original iCalendar text of each event. A declared loss means the
    *target* can't hold something; the backup still has it.

## What USMP doesn't do yet

| Not yet | Status |
|---|---|
| Tasks, reminders lists, notes | Tasks are [Phase 4](plan/ROADMAP.md). Tasks (`VTODO`) inside a `.ics` file are reported, not copied |
| Outlook / Microsoft 365 | Planned in Phase 3 |
| Ongoing sync | USMP copies once. Running the same migration again adds only new events and never duplicates, but changes and deletions in the source after the first run are not copied |
| Installers | Install with `pipx` for now; Homebrew and standalone downloads are planned |
| Graphical app | Command line only. A local web interface is [Phase 5](plan/ROADMAP.md) |

## Backups are plain files unless you encrypt them

The `.usmp` backup and the progress file next to it hold your data and are readable only by your
user account. Anyone who gets a copy of the backup can read it, unless you protect it with a
passphrase (`--encrypt`, after installing the optional add-on:
`pipx install --force 'usmp-protocol[google,encryption]'`). A forgotten passphrase cannot be
recovered. Delete backups you no longer need. See the
[threat model](security/threat-model.md).

## Moving into Google Calendar

USMP keeps what Google would otherwise change, so it comes back out exactly. That includes meeting
links from Zoom, Teams and others, booked rooms, the location as written, and invitations from
other people. These can't be stored, and are declared:

| Not kept | Why |
|---|---|
| Out-of-office, focus-time and birthday event *types* | Google only lets apps import ordinary events. The event itself, its time and its details are kept |
| Group attendees (mailing lists as a guest) | Google has no equivalent |
| Attachments that aren't Google Drive files | Google only stores Drive files |
| Chair and non-participant roles, delegated replies | Google has no equivalent |
| Reminders after the start, sound reminders, more than 5 reminders | Google's reminder limits. The first 5 are kept |
| Meeting links, only when one event has so many that they don't fit Google's 1,024-character limit | They are still in the event's notes |

Good to know:

- **No invitation emails are sent.** Guests are copied, but nobody is notified.
- **Invitations from someone else** show your calendar as an extra guest in Google, because Google
  requires it. USMP leaves that guest out when reading back, so nothing changes if you move again.

## Moving into iCloud, Nextcloud or another CalDAV server

| Not kept | Why |
|---|---|
| A calendar's default time zone | It can't be set over CalDAV. Every event keeps its own time zone |
| A calendar's colour or description | Only when the server refuses them |
| A calendar's name, colour and description, when you pick an existing calendar to merge into | The existing calendar's own settings stay |
| A calendar whose name is already taken | Created as `Work (2)`, shown in the report |

iCloud limits how fast apps can write. If it slows you down, set `workers=2`
(see [CalDAV guide](guides/caldav.md#large-calendars-and-busy-servers)).

## Moving to or from a `.ics` file

`.ics` is the most complete format, so very little is lost going *into* it. Reading an `.ics`
file made by another app, these are declared because the calendar model doesn't hold them:

- Alarms at a fixed date and time, or relative to the end of an event
- Files embedded inside the event (links to files are kept)
- Unusual statuses, privacy classes or attendee details that aren't part of the standard
- Unknown `X-` properties from other apps, and to-dos, journals or free/busy blocks in the file
- Attendees without an email address
- Unknown time-zone names: times are converted to UTC so they stay at the same moment

The original text of every event is kept in the backup either way.

## Moving out of Google Calendar

Google-only details (event types, colour ids and other app data) travel with each event as hidden
data, in `.ics` files and on CalDAV servers alike. Other apps don't show them, but moving the
calendar back into Google restores them. Details from one provider that a *different* provider
can't take, for example another app's data going into Google, are declared.

## Contacts in `.vcf` files

Names, organisations, emails, phones, addresses, web pages, chat accounts, birthdays (also
without a year), anniversaries, notes, labels, groups, photos and related people are all kept.
Anything else on a card (Apple's social profiles, phonetic names, `GENDER`, …) stays with the
contact exactly as written and is written back into vCard files. Declared:

| Not kept | Why |
|---|---|
| An address book's description | A `.vcf` file has nowhere to keep it |
| An address book name that isn't a safe file name (`Work/Home`) | The file is called `Work-Home.vcf` |
| Details of a value such as its language (`LANGUAGE`, `PID`, `ALTID`) | The contacts model has no place for them |
| A card's missing UID | One is made from the card's contents |

Each `.vcf` file is one address book. A folder of one-card-per-file exports becomes one address
book per card, so combine them into one file first.

## Contacts on iCloud, Nextcloud and Fastmail

Everything above for `.vcf` files applies; the cards are the same. Declared:

| Not kept | Why |
|---|---|
| Address book names and descriptions, going into iCloud | iCloud has one address book and cannot make another: everything is merged into it |
| An address book name that is already taken | A new one is made as `Work (2)` |
| Name and description, with `addressbook=` | Merging keeps the existing address book's own |

## Contacts in Google Contacts

Everything above for `.vcf` files applies. Details Google has no exact place for (vCard types,
the preferred email, a second note, another app's details) are written in Google's nearest form
and also kept privately on the contact, so they come back exactly
([guide](guides/contacts-google.md)). Declared:

| Not kept | Why |
|---|---|
| Address book names and descriptions | Google has one contacts list: everything goes into it |
| Photos larger than about 6 KB, byte for byte | Google re-encodes uploaded photos; its copy is kept |
| A value too large to keep beside the contact (over 8,000 characters) | Google's nearest version is written |

An edit made in Google Contacts to such a field always wins over the kept original.

## Warnings about your data

These are not losses. USMP points them out in the preview and changes nothing:

- an event that ends before it starts, usually a flight whose arrival time was entered in the
  wrong time zone
- a timed (not all-day) event lasting more than 7 days
- a contact with no name, organisation, email or phone, two cards with the same UID, or a very
  large photo

## Tested so far

| Path | Result |
|---|---|
| `.ics` → Google Calendar, 1,000 events (recurring series, exceptions, many time zones), real account | 0 mismatch, 0 missing, 0 declared losses |
| `.ics` ↔ CalDAV (Radicale), on every code change | 0 mismatch, 0 missing |
| `.vcf` ↔ CardDAV (Radicale), 1,000 synthetic contacts with groups and photos, on every code change | 0 mismatch, 0 missing, 0 declared losses |
| `.vcf` ↔ Google Contacts (simulated People API), 1,000 synthetic contacts, on every code change | 0 mismatch, 0 missing; only the address book's name declared |
| iCloud, Nextcloud and Google Contacts, real accounts | In progress |
| `.vcf` → `.vcf` and JSON, 1,000 synthetic contacts and Apple, Google, Outlook and vCard 4.0 exports, on every code change | 0 mismatch, 0 missing, 0 declared losses for the synthetic contacts |

Found something missing from this list? [Open an issue](https://github.com/starLORD03/usmp/issues).
