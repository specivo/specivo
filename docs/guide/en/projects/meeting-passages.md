---
description: Citing meeting passages in Specivo — select what was said, link it to an issue or wiki page, create an issue, record a decision or an action item, and read the quotes on the issue and the page.
---

# Citing meeting passages

What a meeting decided is only useful when you can find it again from the work it concerns. In
Specivo you select passages of a [meeting](meetings.md)'s transcript and tie them to an issue or a
wiki page, or turn them into an issue, a decision or an action item. The issue or the page then
shows the quote, with a link that plays the recording at that point.

People cite a dialogue, not one sentence. So a selection can hold **several ranges** of the same
meeting: for example a question at minute 4 and the answer at minute 9. Specivo keeps such a
selection as an **excerpt**: one or more parts, each a run of passages, optionally starting and
ending in the middle of a passage.

## Who can do what

| You can | With |
|---|---|
| Select passages, link them to an issue or a page, add an action item, confirm, reject or remove links | *Create and edit meetings* |
| Create an issue from passages or from an action item | *Create issues* (from an action item also *Create and edit meetings*) |
| Record a decision from passages | *Manage decisions* |
| See the quotes on an issue or a page | the right to open the meeting, and to see the issue or page |

The selection toolbar offers only the actions you may take.

## Selecting passages

On the meeting's **Transcript** tab:

- **Click** a passage to select it. **Shift+click** another to select everything in between.
- **Ctrl+click** (**Cmd+click** on a Mac) adds another range of the same meeting. So does **Add to
  selection** on the toolbar: then select the next passages.
- On a meeting with a recording, a plain click also plays the recording from that passage (see
  [The player](meetings.md#the-player)). Shift+click and Ctrl+click (Cmd+click) select without
  moving the player.
- **Drag** over words to select part of a passage.
- With the keyboard, **Shift+↑** and **Shift+↓** extend the selection, and **Esc** clears it.
- On a touch screen, use the passage's menu button: **Select this passage**, **Add to selection**,
  and the actions below.

A selection holds at most 50 ranges. Ranges are kept in time order; ranges that overlap or touch
become one.

### The toolbar

While passages are selected, a toolbar at the foot of the window names them (for example "Passages
12–14, 20 selected") and offers:

| Button | Key | What it does |
|---|---|---|
| **Link** | <kbd>L</kbd> | Link the selection to an issue or a wiki page |
| **Create issue** | <kbd>I</kbd> | Create an issue from it |
| **Decision** | <kbd>D</kbd> | Record a decision from it |
| **Action item** | <kbd>A</kbd> | Add an action item from it |
| **Add to selection** | | Add another range |
| **Clear** | <kbd>Esc</kbd> | Clear the selection |

![Two ranges of a transcript selected, with the toolbar](../../assets/img/meeting-selection.webp)

Each action opens a small dialog that repeats the **Selected passages**:

- **Link to an issue or page**: type an issue key or a few words of its subject, or a page as
  `wiki:ACME/page-name`. **The passages** either **discuss it** or **ask for work on it**.
- **Create an issue from the passages**: **Tracker**, **Subject** and **Assignee (optional)**. The new
  issue links back to the passages either way. **Copy the quote into the issue** puts the words in its
  description too, and only while it is ticked does the dialog offer them as the subject: untick it, and
  the offered subject goes (one you typed or changed stays). It is not ticked when the meeting is open only to its participants or the project
  is public, because more people may read the issue than the transcript; the dialog says why. Beside the box
  it also says: "Everyone who can see the new issue will read the copied words." In a meeting with a [redaction](meeting-review.md#redacted-text) the words are never copied:
  the box cannot be ticked, and the issue gets only the link to the passages (and, in the meeting's
  own project, a `meeting:ACME/12#p34` reference in its description). The same holds over the API
  and for AI agents, whatever they ask for; the answer says the quote was not copied because the
  meeting has redactions.
- **Record a decision**: **Title**, **What was decided**, **Why (optional)** and **Status**
  (**Accepted** or **Proposed**). The selected passages become the decision's source in the
  [decision log](../wiki/decisions.md), where the decision reads "Decided in meeting “…” at 00:14:10".
- **Add an action item**: **What needs doing**, **Assignee (optional)** (one of the meeting's
  participants; add participants to the meeting to assign items) and **Due date (optional)**.

![The link dialog](../../assets/img/meeting-link-dialog.webp)

## What cites a passage

A passage where something cites the transcript carries a marker. Select it to see what cites the
passage: the issues and pages it is linked to, with who or what made each link, and the decisions and
action items taken from it, with their state. The list opens under the passage's text and moves the
next passages down, so it never hides them. Select the marker again, or press <kbd>Esc</kbd>, to close it.

- Links made by a rule or a model (see below) have **Confirm** and **Reject**. A rejected link is not
  made again.
- Links people made have **Remove link**.

![The marker of a passage, open](../../assets/img/meeting-citations.webp)

### Issue keys in a transcript

When someone says or types an issue key, such as `ACME-14`, Specivo links that passage to the issue
by itself after the import, and again after each edit of the passage. Such a link is marked as made by a
rule, and you can confirm or reject it. When the key leaves the passage's text, its link goes too,
unless someone confirmed or rejected it.

A key of the meeting's own project always links. A key of an issue in another project links only on
the rights of whoever wrote it, by importing the transcript or by adding the key in an edit of the
passage's text: they must see that issue and be allowed to edit it, just as when they link it by hand.
Splitting, merging, changing the speaker, or redacting a passage writes no words, so it links no such
key, and a key someone else wrote is never linked on the rights of whoever edits the passage later. For an agent, the person it works for must be
allowed too, and an API key limited to some projects links nothing outside them. A key that does not
qualify makes no link, and nothing tells anyone it was there. A link made this way names its maker,
and the audit log records it.

A link stays as long as its key stays in the text, even when someone with fewer rights edits the
passage later. A key that person adds is judged on their own rights.

### When the transcript changes

Citations follow their words through review:

- A split or a merge keeps each part on its own words.
- Deleting a passage inside or at the end of a range closes the range up. Deleting every passage of a
  part drops that part.
- A passage where a cited range starts or ends cannot be deleted until those links are removed; a
  passage inside a range can.
- A merge moves a passage's decisions and action items to the first passage. When a passage they
  came from is deleted, a decision stays on the meeting and an action item stays without a passage.
- Replacing the whole transcript removes its links (the import dialog asks first). Adding passages
  after it keeps them.

## Summary and outcomes

The meeting's **Summary and outcomes** tab lists:

- **Decisions** taken from the meeting, with their status and the passages they come from;
- **Action items**, with their state (**Open**, **Done** or **Dropped**), who they are for, the due
  date, the passage they come from, and the issue that tracks them.

**Create issue**, next to an open action item without one, creates an issue from it: the subject
comes from the item, and the issue gets the item's assignee (when they may be assigned issues in the
project) and due date. An open item reads as done while its issue is closed, for readers who may see
that issue.

Decisions, action items and a summary can also come from an agent's proposals, which someone who
manages meetings accepts on the same tab; see [Reviewing proposals](meetings.md#reviewing-proposals).

Open action items also appear on the [agenda](meeting-series.md#the-agenda) of a series' next meeting.
Agents can list a project's open action items that no issue tracks with the knowledge report
(`specivo_knowledge_report`, rule `action_item_without_issue`).

![The Summary and outcomes tab](../../assets/img/meeting-outcomes.webp)

## Quotes on issues and pages

An issue or a wiki page that passages are linked to shows a **Conversations** block, with the number of
quotes. Messages linked from [chats](../integrations/chats.md) stand there too, and each quote says whether
it is from a meeting or a chat. For a quote of a meeting:

- each quote shows its parts in time order, with "…" marking the words left out between them;
- the speaker and the time of each passage; the time plays the recording from there (or opens the
  meeting at that passage);
- a **Not verified** badge when the transcript is not [verified](meeting-review.md#marking-a-transcript-verified);
- **Show more** opens a long quote, and **Read the rest in the meeting** follows a quote that was cut.

Readers see only quotes of meetings and chats they may open. When there are none, the block is not on the
page at all.

![The Conversations block on an issue](../../assets/img/issue-conversations.webp)

## Meetings in the link graph

Meetings are part of the project's [link graph](../wiki/history-linking.md#seeing-the-graph):

- A meeting is drawn as a rounded square in its own colour, named **Meeting** in the legend.
- The issues and pages it is attached to, and those its passages are linked to, connect to it
  ("discussed in"), and so do its version and sprint ("meeting for"). **Meetings and chats**, under
  **Show links**, shows or hides these lines.

For AI agents, `specivo_get_links` takes a meeting (`meeting:ACME/12`) and returns the passage, the
excerpt and the quote of each link. The **context pack** of an issue or a page
(`specivo_context_pack`) lists the passages linked to it, verified transcripts and recent meetings
first. `specivo_show_issue` and `specivo_read_wiki` add a **Conversations** line with up to five
quotes, from meetings and chats together.

The people who spoke in a meeting can count in **who knows about it** (`specivo_who_knows`) when the
project adds `meeting_speaker` to its people in the link graph. It is off by default; there is no box
for it on the settings page yet, so set it through the REST API (`graph_people_edges` on
`/api/v1/projects/ACME/`). See [People in the link graph](index.md#people-in-the-link-graph).

As everywhere, meetings, quotes and speakers appear only to readers who may open the meeting, and an
agent is judged together with the person it works for.

## What's next

- [Meeting series](meeting-series.md) — recurring meetings with an agenda of open topics and action items.
- [Decision log](../wiki/decisions.md) — decisions recorded from meetings and elsewhere.
- [What agents can do](../ai-agents/capabilities.md) — the MCP tools that read and link meetings.
