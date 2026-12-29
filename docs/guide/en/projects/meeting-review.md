---
description: Reviewing a meeting transcript in Specivo — play the recording at a passage, correct text and speakers, split, merge and delete passages, mark the transcript verified, and read who changed what in the History tab.
---

# Reviewing a transcript

An imported transcript is usable as it is: you can search it, link it and quote it. Speech-to-text
still mishears names and numbers, and splits turns in odd places, so a meeting's transcript can be
**reviewed**: you listen to the recording, correct the passages, and mark the transcript
**Verified** when it is right. Quotes from a transcript that is not verified carry a **Not
verified** badge wherever they are shown.

Reviewing needs *Create and edit meetings* (see [Who can do what](meetings.md#who-can-do-what)).
People who may only view meetings see the transcript, the player and the **History** tab, but none
of the review controls.

## Review mode

On the meeting's **Transcript** tab, select **Review**. Each passage then gets its tools:

- **Edit**: opens the passage in the editor.
- **Merge with next**: joins the passage with the one after it.
- **Delete**: removes the passage.
- **History**: the changes to this passage alone.

At tablet and phone width, these sit behind the passage's **⋯** menu button. Select **Review** again
to leave review mode; if a passage has text you typed and did not save, you are asked first.

![Review mode with the player bar and a passage open in the editor](../../assets/img/meeting-review-mode.webp)

### While the recording plays

The player bar (see [The player](meetings.md#the-player)) works in review mode too. The passage
being played is highlighted, and with **Follow playback** on it is scrolled into view, except while
you are editing a passage. Select a passage's play button (its time) to play from there; in review
mode a click elsewhere on the row does not jump. Without a recording, the same review tools are there,
without the player bar.

### Editing a passage

The editor has:

- **Text**: the passage's words.
- **Speaker**: one of the meeting's speakers, **No speaker**, or **New label…** to type a new speaker
  label (then map it on the [Speakers](meetings.md#speakers) screen).
- **Save**, **Cancel** and **Split at cursor**.

**Split at cursor** cuts the saved text where the cursor is, into two passages. Save what you typed
first. If the recording is playing inside that passage, the cut takes the playing time; otherwise the
times are divided in proportion to the text.

**Merge with next** asks first when the next passage has another speaker; the first passage's
speaker is kept. **Delete** asks first, and the text stays readable in the history. A passage where a quote that
issues, pages, decisions or action items point at starts or ends cannot be deleted until those links
are removed (see [Citing meeting passages](meeting-passages.md)).

When someone else saved the same passage while you were editing it, your editor stays open: it shows
their version above, keeps only what you changed, and says so. **Save** again replaces their version
with yours. If this happens during a split, the passage is redrawn and you are asked to split again.

### Marking a transcript verified

**Mark verified**, at the top of the meeting page, marks the transcript as checked. The header then
reads **Verified** and "Verified by NAME on DATE". **Remove verification** takes the mark away.

Any later edit, split, merge or delete turns a verified transcript back to **Not verified** at once.
Only a person signed in to Specivo can mark a transcript verified: API keys and AI agents cannot.

### Keyboard shortcuts

**Keyboard shortcuts**, next to **Review**, shows the list. The keys work while the focus is in the
transcript, its tools or the player; the plain keys never fire while you type in a field.

| Key | What it does |
|---|---|
| <kbd>Space</kbd> | Play or pause |
| <kbd>↑</kbd> / <kbd>↓</kbd> | Previous or next passage |
| <kbd>Enter</kbd> | Edit the passage (review mode) |
| <kbd>Ctrl</kbd>+<kbd>Enter</kbd> | Save the edit |
| <kbd>Esc</kbd> | Cancel the edit (asks if you typed text), close a menu or the shortcut list |
| <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>S</kbd> | Split the passage at the cursor |
| <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>M</kbd> | Merge the focused passage with the next one |
| <kbd>?</kbd> | Show or hide the shortcut list |

Some browsers keep <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>S</kbd> (Firefox: screenshot) or
<kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>M</kbd> (Chrome: profiles) for themselves; the buttons do the
same. The keys for selecting passages are on
[Citing meeting passages](meeting-passages.md#selecting-passages).

## The History tab

The **History** tab lists every change to the transcript, newest first, 50 a page (the pager below
the list leads to the older ones): who made each change
("for NAME" when an agent acted for a person), when, and what it was: an import, an edit of the text,
a change of speaker, a split, a merge, a delete, or a verification.

- An edit of the text shows a word diff: removed words struck through, added words underlined.
- A change of speaker shows "Old → New".
- A split shows the second part; a merge shows the text after it.

Names show only to members of the project (a membership through a group counts) and to
administrators. Other readers of a public project see "a project member", or "an agent" for an
agent, in place of each name. The same holds for `GET .../meetings/12/revisions/`: there
`user` and `on_behalf_of` come without an id or login for those readers, and `own_key` says when
a person used their own API key. An agent sees names only while the person it works for would too.
The same rule names who verified the transcript ("Verified by", `verified_by`), who deleted the
recording (`media_deleted_by`), who redacted or purged (`GET .../redactions/`) and who mapped a
speaker ("Mapped by", `mapped_by_user` and `on_behalf_of` in `GET .../speakers/`). On a speaker
mapping made with a person's own API key, `own_key` is true and `on_behalf_of` is null.

To follow one passage, type its number in **Passage number** and select **Show its changes** (or use
**History** on the passage in review mode). Its changes page the same way, and the pager keeps the
passage. **All changes** shows everything again.

![The History tab with a word diff](../../assets/img/meeting-history.webp)

## Redacted text

Sometimes a secret is said out loud. **Redacting** hides part of a passage, or a whole passage:

- The redacted words show as `[redacted]` in the transcript, in quotes, in search, in the history of
  that passage (old versions included) and for AI agents.
- Only global administrators and people who manage the project, signed in, still see the text. An
  API key sees the placeholder, an administrator's own included.
- While a meeting has a redaction, its recording plays only for those administrators, since it still
  holds the words.
- The transcript keeps its verified mark. The history marks the change as **Text hidden**, and the
  security audit log records who redacted which passage, never the text.

### Issues and decisions that hold a copy of the words

An issue created from passages with **Copy the quote into the issue** holds the words as they were
said, in its description and its history. An issue created from passages without the quote may hold
them too: you may have typed or pasted them into its subject, and before Specivo 0.23.0 the dialog
filled the subject from the selection even when the quote was not copied. Two more kinds of item may hold them:

- an issue made from an **action item**: its subject is the action item's text, which may be the
  transcript's words. Every issue made from an action item counts, with or without passages behind
  the item, and also when the transcript is imported only later, because Specivo cannot tell
  whether its text was typed or taken from what was said;
- a **decision** whose source is a selection of the meeting's passages (marked from the selection
  toolbar, which fills in its title and statement) or one passage (`meeting:ACME/12#p34` as its
  source): its title and statement may hold the words.

A redaction changes only the transcript, so it does not reach those copies. It still goes through at
once, and it tells you which issues and decisions hold a copy:

- The redaction's answer (`quote_copies` in the REST response) lists the issues (`issues`) whose
  copied words came from the redacted passage, or from a passage it was split from or merged with,
  and the decisions (`decisions`, refs like `decision:ACME/3`), each with its `kind`. You see the key
  or ref and the title of the items you may see; the others are only counted (`hidden_count`, issues
  and decisions together), so ask someone who can see them to edit them.
- The meeting's **History** tab shows the same list to everyone who may review the transcript, for
  as long as the redaction stands: "Issues and decisions made from this transcript hold or may hold
  words a redaction hid".
- Specivo does not change those items. Edit each description, title or statement to remove the
  words; an issue's own history keeps the earlier version, a decision keeps none.
- Issues made from action items and decisions are always listed as "may hold the words", after any
  redaction of the meeting. A deleted decision is no longer listed; an issue stays listed after its
  action item is deleted.
- A decision whose source is the whole meeting (`meeting:ACME/12`, no passage) is not listed, nor
  words typed into a decision or issue later: anyone can type any text.
- Issues created from passages without the quote, issues created before Specivo 0.21.0 that were
  still linked to their passages at the upgrade, and issues
  created before a later import into the transcript (replace or append) or the delete of a passage
  they took words from, are listed as "may hold the words" after any redaction of the meeting:
  Specivo cannot tell which passages they hold words of.
- An issue counts for every passage you selected, also when the copied quote was cut short: its
  subject and description may hold words of any of them.
- The list keeps an issue after its link to the passages is removed (from Specivo 0.21.0 on): the
  words are still in it. An issue unlinked before the upgrade is not listed; check such issues yourself.
- Specivo cannot know about words someone types or pastes from passages they did not select into an
  issue created with the quote, or into an issue not created from this meeting's passages: anyone can
  type any text. Those issues are listed only for the passages they were created from, or not at all.
- Once a meeting has a redaction, new issues created from its passages get only the link, never the
  words, and the dialog does not offer them as the subject (see [Selecting passages](meeting-passages.md#selecting-passages)).

Only an instance administrator can undo a redaction (see
[Undoing a redaction](#undoing-a-redaction)). A redaction is made through the REST API from a signed-in session
(`POST /api/v1/projects/ACME/meetings/12/passages/34/redact/`), by someone who may review the
transcript; API keys cannot redact. Importing the transcript again into a meeting with redactions
brings the file's text back, so the import dialog asks first, and only an instance administrator
signed in in a browser may do it, as for an undo. After a purge nobody may (see
[A meeting that already has a transcript](meetings.md#a-meeting-that-already-has-a-transcript)).

### Undoing a redaction

A redaction made by mistake, or one that hid more than it should, can be undone by a global (instance)
administrator. Project administrators, API keys and AI agents cannot undo.

1. Open the meeting's **History** tab, signed in as a global administrator.
2. On the redaction's row (**Hid part of a passage**), select **Undo redaction**.
3. Read what will happen and select **Undo redaction** again. **Cancel** or <kbd>Esc</kbd> closes the
   dialog without changing anything.

What an undo does:

- The hidden words go back into the passage, in place of its `[redacted]`, and every reader of the
  meeting sees them again.
- The earlier versions in the history show their text again. A version that another redaction of the
  same passage (or of a passage it was split from or merged with) also hides stays **Text hidden**.
- If the passage changed since the redaction (it was edited around the `[redacted]`, split, merged or
  deleted), the words cannot be put back. Specivo leaves the passage as it is, says so in a message,
  and shows the words on the new **Undid a redaction** row of the history, so you can edit the passage
  and add them yourself.
- If another redaction of the same passage (or of one it was split from or merged with) still covers
  the words, they stay hidden with it: the **Undid a redaction** row reads `[redacted]` until that
  redaction is undone too. If that redaction was purged, the words are gone.
- The redaction's row stays in the history, marked **Undone**, followed by an **Undid a redaction** row.
  The security audit log records who undid which redaction (`meeting_transcript_redaction_undone`),
  never the text.
- Once the meeting has no redaction left, its recording plays for every reader again.

A purged redaction cannot be undone: its words are gone. Through the REST API, from a signed-in session:
`POST /api/v1/projects/ACME/meetings/12/redactions/<redaction id>/undo/` with the body
`{"confirm": true}`. The answer's `span_placed` is `false` when the words could not be put back into the
passage.

### Purging redacted text permanently

A redaction hides the words from everyone but administrators: they can still read them. When the
words must be gone for everyone, for example for an erasure request, an administrator can
**purge** the redaction:

1. Open the meeting's **History** tab, signed in as a global administrator or as someone who
   manages the project.
2. On the redaction's row (**Hid part of a passage**), select **Purge text permanently**.
3. Read the warning and select **Purge text permanently** again. **Cancel** or <kbd>Esc</kbd> closes the
   dialog without changing anything.

What a purge does:

- The hidden words are deleted from Specivo's database, together with the earlier versions kept
  in the history of this passage and of the passages it was split from or merged with (also those
  another redaction kept, since they may hold the same words). Nobody can read them afterwards,
  administrators included.
- The passage keeps `[redacted]`, and the history keeps the redaction's row, now marked
  **Text purged**. Rows whose text was hidden stay marked **Text hidden**.
- The security audit log records who purged which redaction (`meeting_transcript_redaction_purged`),
  never the text.
- Purging an already purged redaction changes nothing.
- No transcript can be imported into the meeting any more, by anyone, administrators included,
  whether replacing the transcript or adding after it: the original file would bring the purged
  words back. The import dialog says so and offers no **Import** button (see
  [A meeting that already has a transcript](meetings.md#a-meeting-that-already-has-a-transcript)).
  A speech service transcript waiting for an import is dropped, and its job shows why. This holds
  for this meeting only: Specivo cannot recognise the same file imported into another meeting.

!!! warning "A purge cannot be undone"
    There is no way to get purged text back from Specivo. Copies outside the transcript are not
    changed: the meeting's **recording** still holds the spoken words (delete it on the meeting's
    page if it must go too), an issue created with **Copy the quote** keeps its copy (the **History** tab lists such issues, see
    [Issues and decisions that hold a copy of the words](#issues-and-decisions-that-hold-a-copy-of-the-words)), another redaction that hid the same
    words (said again, or in another passage) keeps them until it is purged too, and
    **database backups** keep the text until they expire. Your administrator can clear the
    database's old row versions and age out backups as described in
    [Erasing purged text from the database and backups](../install/backup-restore.md#erasing-purged-text).

API keys and AI agents cannot purge. Through the REST API, from a signed-in session:
`POST /api/v1/projects/ACME/meetings/12/redactions/<redaction id>/purge/` with the body
`{"confirm": true}`; `GET /api/v1/projects/ACME/meetings/12/redactions/` lists the redaction ids.

## What's next

- [Citing meeting passages](meeting-passages.md) — link passages to issues and pages, and record
  decisions and action items.
- [Meetings](meetings.md) — importing transcripts, speakers and recordings.
