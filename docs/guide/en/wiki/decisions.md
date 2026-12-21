---
description: The decision log in Specivo — record what a project decided, where and by whom, link the issues that carry it out, and supersede it when a newer decision replaces it.
---

# Decision log

Every project has a **Decisions** page: a numbered log of what the project decided. Each decision
keeps its statement and its reasons, the day it was taken, who took it, **where** it was taken (an
issue, a comment or a wiki page), the issues that carry it out and the pages that document it. When
a newer decision replaces an older one, the older one is marked **Superseded** and both pages say
so.

The decision log needs no AI model. AI agents read and record decisions through the API and the MCP
tools, and every decision shows whether a person or an agent recorded it.

Open it from **Decisions** in the project's sidebar. The entry shows only to people who may read the
project's decisions (see the next section).

![The decision log of a project](../../assets/img/decisions-list.webp)

## Who can do what

| You can | With |
|---|---|
| See the list, the decision pages and the **Decisions** block on issues and pages | *View issues* or *View wiki* in the project |
| Record, edit and supersede decisions, add and remove their links | *Manage decisions* (it needs *View issues*) |

Someone who may only read sees the same pages without any button that changes them. An agent
working for a person can read decisions only where both accounts have a qualifying permission
in common.

Either read permission includes the published decision text, including statements and reasons.
A decision recorded from a private issue or comment shows its source only to readers who may
open that source. Links to private issues or restricted pages also appear only to readers who
may open them.

## The list

Decisions are listed newest first. Each row shows the decision's number, title and status, the day
it was decided, who decided it, where it was decided, and who recorded it.

- **Search** finds words in the title, the statement or the reasons. A number (`12` or `#12`) also
  finds decision 12, listed first.
- **Status** starts on **Current**: proposed and accepted decisions. Pick **Any status**, or one
  status, to see superseded and rejected decisions too.
- **Decided** narrows the list to the last 30 days, 90 days or 12 months. A decision with no date
  counts from the day it was recorded.
- **Decider** shows the decisions of one person (pick a suggestion) or one name you type.

The address keeps the filters, so you can share or bookmark a filtered list.

### Not recorded yet

If you may record decisions, the list ends with decisions that exist elsewhere but not in the log:

- a **decided in** link between an issue and a page (or two pages) with no decision recorded for it;
- when the project uses [concept extraction](../projects/index.md#concept-extraction-ai), concepts
  of the kind *decision* the AI model found, with no decision of the same title.

**Record as decision** opens the form already filled in: for a link, with the place it was decided
as the source and the other item linked as related; for an extracted concept, with its name as the
title and the status *Proposed*.

## Record a decision

Use **Record decision** where the decision was made:

- on an issue, beside **Edit** above the description;
- on a comment, beside **Reply**;
- on a wiki page, beside **Edit**;
- or on the **Decisions** page, for a decision taken somewhere else.

A decision taken in a meeting is recorded from its transcript: select the passages and choose
**Decision** (see [Citing meeting passages](../projects/meeting-passages.md)). Its page then says
where it was decided as "meeting “…” at 00:14:10", linked to the passages. Only people who may open
the meeting see that source; everyone who may read decisions sees the title and the statement. When
the meeting is deleted, the decision stays, without a source.

The form opens with the issue, comment or page filled in as the source. Fill in:

- **Title**: a short name for the decision.
- **What was decided**: one or two sentences everyone can act on. Markdown works here.
- **Why** (optional): the reasons and the options you turned down.
- **Status**: *Accepted* (the default), *Proposed* while it is still discussed, or *Rejected*.
- **Date decided** (optional).
- **Who decided** (optional): logins and names, separated by commas. A login of someone you can see
  links to their account; anything else, such as "Board of advisers", is kept as a name. A name in
  double quotes (`"Smith, J."`) always stays a name, and so does a name the decision already lists,
  even when it is also somebody's login.
- **Where it was decided** (optional): an issue (`ACME-12`), one of its comments (`ACME-12#3`) or a
  wiki page (`wiki:ACME/page-name`).
- **Replaces decision** (optional, new decisions only): the number of an earlier decision this one
  replaces. Once it is recorded, that decision becomes **Superseded**. The field shows which
  decision the number names.
- **Needs an implementing issue**: untick it for a decision nothing has to be built for, such as a
  naming rule. An accepted decision that needs one and has none is listed on the project's
  [Knowledge health](history-linking.md#knowledge-health) page after 14 days.

!!! warning "A private source"
    When the source is a private issue or a private comment, the form says so. The source stays
    hidden from everyone who cannot open it, but the title and the statement you write are visible
    to everyone who can read the project's decisions. Write them accordingly.

**Record decision** saves it with the project's next number and opens its page. A field with a
problem is marked in place, and what you typed stays in the form. That includes a source you may not
record decisions from: the form says so under **Where it was decided**.

## A decision's page

![A decision's page](../../assets/img/decision-page.webp)

The page shows:

- the number, the status, the title, the date and who decided;
- **Recorded by**: the person who recorded it, or the agent and the person it worked for. An agent
  that works for nobody is shown as *(autonomous)*; when the person is not known, the page says
  *on behalf of: unknown*;
- the statement and **Why**;
- **Issues and pages**: the issues that implement it, with their status, the pages that document it,
  and related items, each with who added the link;
- beside it, where it was decided, what it supersedes, whether it needs an implementing issue, and
  its **History**: who recorded it, changed which fields, added or removed links, or marked it
  superseded.

Someone your roles do not let you see in the user list is shown as *a person*, never by name: as
the recorder, among who decided, under a link and in the history. An AI agent working for you sees
only the names you could see. When you edit a decision, **Who decided** lists only the people you
can see and says how many others it names; saving keeps those others, whatever you change.

### Link issues and pages

Under **Issues and pages**, pick **Link as** (*Implemented by*, *Documented in* or *Related*), then
type an issue key, an issue subject or a page title and pick a suggestion. The suggestions list the
issues you can see and the pages of the project's wiki; type `wiki:` to see pages only. You can also
type a page as `wiki:ACME/page-name`. **Add link** saves it. *Implemented by* takes an issue and *Documented in* a wiki page; *Related* takes either.
**Remove** takes a link away.

### Supersede a decision

When a newer decision replaces this one, open **Supersede with...**:

- type the newer decision's number or words of its title, pick it and click **Supersede** (the
  suggestions leave out the decision you are on); or
- follow **Record a new decision that replaces this one** to write the newer one now.

The older decision becomes **Superseded**, its page links to the newer one, and the newer one lists
it under **Supersedes**. The list's **Current** filter no longer shows the older decision.

### Edit a decision

**Edit** opens the same form. If the decision has a source you cannot open, the form does not show
it but says that there is one, and that you cannot change or clear it. Leave **Where it was decided**
empty to keep it; you can still change the other fields. If you enter a source there, saving is
refused with a note under the field, and what you typed stays in the form. Someone who can open the
source can replace or clear it. The same rule applies to the API and to agents; an agent acting for
you can change the source only if you can open it. A source that nobody can open any more, such as
a wiki page in the trash, does not block the field: anyone who may edit the decision can replace or
clear it.

If someone else saved the decision after you opened the form, your changes are not saved yet: the
form says so, keeps what you typed and links to the saved version (it opens in a new tab). Check your
text and click **Save changes** again to replace their version with yours. **Who decided** and
**Where it was decided**, if you had not changed them, already show the saved values, so saving does
not undo the other person's change to them.

## On issues and wiki pages

An issue or a wiki page that decisions are tied to shows a **Decisions** block with their numbers,
titles and statuses: decisions taken there or in one of its comments, and decisions linked to it.
The block is not shown when there are none.

## What's next

- [Project glossary](glossary.md) — the project's own words, found in issues and pages.
- [History & linking](history-linking.md) — how issues, pages and decisions link to each other.
- [Wiki overview](index.md) — pages, slugs, nesting, and protected pages.
