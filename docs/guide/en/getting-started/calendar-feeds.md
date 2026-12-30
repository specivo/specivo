---
description: Calendar feeds in Specivo — subscribe to your due dates, versions, sprints and recurring tasks from Google Calendar, Apple Calendar, Outlook or Thunderbird through a secret feed address you can rotate or revoke.
---

# Calendar feeds

A **calendar feed** puts your Specivo dates in the calendar application you already use: Google
Calendar, Apple Calendar, Outlook, Thunderbird or any other application that can subscribe to an
internet calendar (an ICS feed). The application checks the feed for changes on its own, so a new
due date in Specivo shows up there without you doing anything.

A feed works one way. Moving or deleting an event in the calendar application changes nothing in
Specivo.

Open **Calendar feeds** from your account menu (your avatar and name in the header), or select
**Subscribe** on [My calendar or a project's calendar](calendar.md): the form opens filled in for
your items or for that project.

<!-- screenshot: calendar feeds page with two feeds (ACME data) -->

## What a feed includes

When you create a feed you choose what it covers:

- **My items**: the open issues and recurring tasks assigned to you and the meetings you take part
  in, with the client requests you handle and related versions and sprints.
- **One project**: everything in that project that you can see.

You also choose which kinds of items to include (**Issues**, **Versions**, **Sprints**,
**Recurring tasks**, **Meetings**, **Requests**) and how issues are shown: as one all-day event **on the due date**, or
**from the start date to the due date**.

**Requests** is selected by default for new personal feeds. For new project feeds, select it
explicitly if you want to share request deadlines. Anyone with the feed address can see the
client names.

Every feed covers the dates from 30 days ago to a year ahead. Specifically:

- Issues, versions and sprints are all-day events. Closed issues are left out.
- A recurring task is a repeating event; skipped dates, and dates that already have an issue, are
  left out.
- An event carries the item's title, its status, the assignee and a link back to Specivo. Issue
  descriptions and comments are never in a feed.
- A [meeting](../projects/meetings.md) is one event at its own time, with its location and a link;
  its agenda, notes and participants are never in a feed. A meeting series is one repeating event in
  the series' time zone, without its cancelled meetings and with moved ones at their new time.
- A request deadline is one event at its due time, with its client name when available.
  Its link opens the chat at the first message of the request.
  It is visible only if the feed owner can open the chat and is responsible for the request.
- A meeting restricted to its participants is in a feed only when the feed's owner takes part in it
  or created it, administrators included.

A feed always shows what *you* may see right now. A private issue appears only if you can read it,
and a project feed turns empty if you lose access to the project.

## Create a feed and subscribe to it

1. On **Calendar feeds**, under **New feed**, give the feed a name you will recognise later, such as
   "Work phone".
2. Choose **My items** or **One project**. For a project, start typing its name or key and pick it
   from the suggestions.
3. Tick what to include and how to show issues, then select **Create feed**.
4. The page shows the feed's address. Select **Copy** to put it on the clipboard. On a phone you can
   also tap the address: it is selected in full, ready to copy.

    !!! warning "The full address is shown once"
        Specivo keeps only a fingerprint of the address. When you leave or reload the page, only its
        first characters are shown, and the full address cannot be shown again. If you lose it, rotate
        the feed to get a new one.

5. Add the address in your calendar application as a calendar you subscribe to by URL. The command
   has different names in different applications, for example:

    - **Google Calendar** (on the web): **Other calendars**, **+**, **From URL**.
    - **Apple Calendar**: **File**, **New Calendar Subscription**.
    - **Outlook**: **Add calendar**, **Subscribe from web**.
    - **Thunderbird**: **New Calendar**, **On the Network**.

    Use the subscription command, not "import": an imported file is a one-time copy that never
    updates.

Calendar applications decide how often they check a feed. Specivo asks for every 15 minutes, but
some applications check only every few hours, so a change can take a while to appear. A change to
the feed itself (its name, or what it includes) shows the next time the application checks.

A feed answers up to 60 requests an hour, and a project feed up to 240, because a team often
shares one project feed address. An application that checks more often gets "too many requests"
for a while and tries again later.

**Keep the address private.** Anyone who has it can read the items in the feed, without signing in.
Do not paste it into chats, tickets or shared documents.

## The feed list

Each feed shows its name, whether it covers your items or a project, what it includes, when it was
created and when a calendar application last read it, and the first characters of its address (to
tell feeds apart). You can have up to 20 feeds.

## Rotate a feed

**Rotate** gives a feed a new address and shows it once, as when you created it. The old address
stops working at once, so paste the new one into every calendar application that used the old one.
Rotate a feed when you think its address got out, or when you lost it.

## Revoke a feed

**Revoke** removes a feed after you confirm. Its address stops working at once: calendar
applications get "not found" and stop showing new changes (most keep the events they already
fetched until you remove the subscription there). A revoked feed cannot be brought back; create a
new one instead.

## When feeds are revoked for you

Specivo revokes all of your feeds at once, as it ends your other sign-ins and keys, when:

- you use **sign out everywhere**;
- you set a new password because you had to (an administrator set your password, or the old one
  expired), or you reset it with the "forgot password" email link; changing your password because
  you want to keeps your feeds;
- your email address changes (you confirm a new one, or an administrator sets it);
- an administrator resets your password, revokes your feeds, signs you out everywhere, or
  deactivates your account;
- your organisation's identity provider removes your account.

Their addresses stop working at once. Create new feeds and subscribe to them again; reactivating an
account does not bring the old feeds back. If you think a feed address got out, rotate or revoke
that feed yourself.

## When feeds are turned off

An administrator can turn calendar feeds off for the whole instance (see
[Configuration](../install/configuration.md#calendar-feeds)). While they are off, the page says so,
every feed address answers "not found", and no feed can be created or rotated. You can still revoke
your feeds. Turning feeds back on brings the existing addresses back.
