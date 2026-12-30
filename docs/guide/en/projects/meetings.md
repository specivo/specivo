---
description: Meetings in Specivo — plan a meeting, import its transcript from WebVTT, SRT, WhisperX JSON or plain text, map speakers to people, play the recording next to the text, and keep restricted meetings to their participants.
---

# Meetings

A **meeting** keeps what a project talked about: its date and time, its participants, the issues
and pages it concerns, an agenda, and once it is held, the **transcript** and the **recording**. The
transcript is stored as numbered passages, each with its speaker and time, so you can search it,
play the recording from any passage, link passages to issues and pages, and record decisions and
action items from what was said.

**Specivo does not record or transcribe speech itself.** The transcript comes from the tool that held
the meeting (Teams, Zoom, Google Meet), from a speech-to-text program such as WhisperX, or from someone
who typed it, and you import the file. The recording is an optional file you upload to play next to
the text. With a [speech service](../integrations/speech-service.md) connected, a project can also
[send a recording to it](#transcribe-or-convert-with-the-speech-service) for a transcript or a
playback copy.

Each meeting has a number in its project. AI agents and links write it as `meeting:ACME/12`, and a
single passage as `meeting:ACME/12#p34`.

Open the meetings from **Meetings** in the project's sidebar (it shows on every page of the
project to people who may view its meetings), or go to `/projects/ACME/meetings/`.

!!! note "The Meetings module"
    Meetings are a project [module](index.md#modules), on by default. Switched off in a project, its
    meetings are hidden from everyone, administrators included, until it is switched on again.

## Who can do what

| You can | With |
|---|---|
| See the meetings list, open a meeting, read its transcript, play the recording, see the speakers and the History tab | *View meetings* |
| Create and edit meetings, import transcripts, map speakers, upload or delete the recording, attach issues and pages, review the transcript, link passages and add action items | *Create and edit meetings* |
| Delete a meeting (through the API) | *Delete meetings* |
| Create an issue from passages | *Create issues* (and *View meetings*) |
| Record a decision from passages | *Manage decisions* |

The three meeting permissions are in the **Meetings** group of the [role editor](../install/roles.md).
Visitors who are not members of a public project, and signed-out visitors, never see meetings.

Without *Create and edit meetings*, the buttons that change something are not shown, and the server
refuses the change anyway.

### Restricted meetings

**Who can open it**, on the meeting form, has two choices:

- **Everyone in the project**: every member whose role has *View meetings*.
- **Only its participants**: the participants who have an account, the person who created the
  meeting, and administrators. They still need *View meetings* in the project. A project manager who
  is not a participant does not see it. Add yourself as a participant to keep access.

A restricted meeting carries a **Restricted** badge. For everyone else it does not exist: it is
missing from the list, from search, from the calendar and from feeds, and its address answers "not
found". The same goes for everything that comes from it: quotes on issues and pages, links in the
graph, decisions' sources, action items, glossary mentions and notifications. Guests who appear only
in restricted meetings are hidden too.

An AI agent that works for a person sees a meeting only when both the agent's account and that
person may open it.

## The meetings list

The list has two parts: **Upcoming** meetings, soonest first, and **Past** meetings, newest first,
with a pager. Each row shows the date, the time, the location and badges: **Restricted**,
**Held** or **Cancelled**, and the transcript state (**Not verified** or **Verified**).

Times are shown in your own time zone (your profile setting), and the page says which. When a
meeting was planned in another zone, its own time follows in brackets, for example
"03:00–04:00 UTC (10:00–11:00 Asia/Bangkok)". A meeting that ends on a later day than it starts, in
your zone or in its own, names the day it ends: "10:00 – Fri, Dec 11, 16:00". The calendar does the
same.

Filters:

- **Period**: **Within 7 days** of today (or 30, 90 or 365 days, before and after), or **Any time**.
- **Transcript**: **With a transcript** or **Without a transcript**.
- **Series**: the meetings of one [series](meeting-series.md).

**Series** opens the list of meeting series; **New meeting** creates a meeting.

![The meetings list of a project](../../assets/img/meetings-list.webp)

## Create a meeting

**New meeting** opens the form:

- **Title**.
- **Date**, **Starts**, **Ends (optional)** and **End date (optional)**. Without an end date, an end
  time before the start time is on the next day. A meeting that ends on a later day, such as a
  two-day workshop, names its end date; its form opens with the end date filled in.
- **Time zone**: the zone the date and times are written in. Everyone sees them in their own zone.
- **Location (optional)**: a room, or a link to the call.
- **Who can open it**: everyone in the project, or only its participants (see
  [Restricted meetings](#restricted-meetings)).
- **Participants (optional)**: **Add a member** of the project, **Add a guest without an account**
  from the guests the project already has, or **Or add a new guest by name**. Guests are listed by
  name only and get no access to anything.
- **Version (optional)** and **Sprint (optional)**: the release or sprint the meeting is about.
  Type to search: the fields offer the open versions of the project and those shared with it, and
  the sprints that are not completed. A meeting keeps its own version or sprint after it closes.
  The choice shows above the field; its **×** button clears it.
- **Agenda (optional)**, in [Markdown](../reference/markdown.md).

**Create meeting** saves it with the project's next number and opens it. **Edit** on the meeting
page opens the same form with **Status** added: **Scheduled**, **Held** or **Cancelled**. A meeting
is marked **Held** when a transcript is imported. If a field has a problem, the form keeps what you
typed and marks the field. If someone else saved the meeting while you were editing it, the form
asks you to reload it. When you change the date or start time of a meeting that has a transcript,
the times of its passages move with it.

Participants with an account get an in-app [notification](../notifications/index.md) when a meeting
is created with them, when they are added, and when the meeting changes.

![The new meeting form](../../assets/img/meeting-form.webp)

## The meeting page

The header shows the title, the day and time, the badges and, for a meeting of a series, **Part of**
with links to the previous and the next meeting. People who manage meetings also see **Edit** and,
once there is a transcript, **Mark verified** (see
[Reviewing a transcript](meeting-review.md#marking-a-transcript-verified)).

The panel on the right lists **Where**, the **Participants** (guests are marked **Guest**, the
organiser **Organizer**), the version and sprint, a **Download** link for the recording, and who
created the meeting.

The page has four tabs:

- **Transcript**: the player, the transcript and its tools. See below.
- **Summary and outcomes**: the summary, the agenda, and the decisions and action items taken from the
  meeting (see [Citing meeting passages](meeting-passages.md#summary-and-outcomes)). For people who
  manage meetings it also holds the proposals to review, and the tab shows how many are open (see
  [Reviewing proposals](#reviewing-proposals)).
- **Links**: the issues and wiki pages the meeting is attached to. Type an issue key (`ACME-12`), a
  few words of an issue's subject, or a page as `wiki:ACME/page-name`, and select **Attach**.
  **Detach** removes one. Attaching or detaching also needs the right to edit that issue or page.
- **History**: who changed the transcript, and how (see
  [Reviewing a transcript](meeting-review.md#the-history-tab)).

In private projects, **Created by** and the names of people who linked a passage or made an excerpt
follow the project membership rule. A reader outside the project sees a role such as “a project
member” where provenance is shown. In public projects, these names follow the user directory
visibility rules.

![A meeting page with its transcript and the recording player](../../assets/img/meeting-page.webp)

### Reading a transcript

Passages are grouped by speaker turn: the speaker's name starts each turn, and each speaker has
their own colour. Every passage has its time (or its number, when the file had no times). The page
shows 200 passages and loads more as you scroll.

- **Search the transcript** lists the passages that contain your words. **Show in the transcript**
  opens a match in its place.
- The time of a passage is a link to it. A link such as `/projects/ACME/meetings/12/#p34` opens the
  meeting at passage 34 and highlights it.
- Transcript text is always shown as plain text, exactly as imported or corrected.

Without a transcript, the tab explains how to get one and, for people who manage meetings, shows
**Import a transcript**.

## Importing a transcript

**Import a transcript** on the **Transcript** tab (**Import again** once there is one) opens the
import dialog. You need *Create and edit meetings*.

1. Choose **Upload a file** or **Paste text**.
2. **Format** is **Detect** by default. Pick the format yourself when detection guesses wrong.
3. **Shift times by (optional)** adds a time to every passage, written as seconds, `m:ss` or
   `h:mm:ss`. Use it when a second file continues the first, or when the transcript starts later
   than the recording.
4. Select **Preview**. Nothing is stored yet.

### Formats and limits

**Accepted formats and limits**, in the dialog, lists them:

| Format | Where it comes from |
|---|---|
| WebVTT (`.vtt`) | Teams, Zoom cloud recordings, most meeting tools |
| SubRip (`.srt`) | Subtitle files; a `Name:` or `[Name]` prefix names the speaker |
| WhisperX JSON | WhisperX with diarisation (`SPEAKER_00`), or plain Whisper JSON |
| Plain text | Lines `Name: text`, with an optional time first; Google Meet and Zoom saved transcripts |
| Specivo JSON | A transcript exported from Specivo |
| Specivo Speech JSON | A transcript of [Specivo Speech](https://github.com/specivo/specivo-speech) (`"format": "speech-transcript"`, version 1) |

A Specivo Speech transcript keeps its generic speaker labels (**Speaker 1**, **Speaker 2**) for you
to map, and its exact times. The preview also lists what the service reported: its warnings, such as
segments without word timings or a partial transcript, under **Warnings of the speech service**,
and the model each stage ran, and where, under **Models the speech service used**. The models are
there for information and are not counted as warnings. A transcript of another format version is
refused with **Unsupported format version**; export it as version 1 or as WebVTT.

A segment whose speaker is missing from the transcript's speaker list is still imported, under a
stand-in label: **Speaker** followed by its id (for example **Speaker S9**). The preview warns about
it under **Speakers missing from the speaker list**; map that label like any other. A blank id
gives the segment no speaker, and a transcript with more than 500 such ids is refused.

Files must be UTF-8, or UTF-16 with a byte order mark. A transcript can be up to 5 MB and 20,000
passages. A passage longer than 10,000 characters is split.

### The preview

The preview reports what the import would store:

- the format found, and the number of passages, speakers and warnings;
- **Warnings**, grouped by kind, each with its line in the file. They do not stop the import.
  Examples are passages out of time order or overlapping, empty or repeated passages skipped,
  passages without a speaker, long passages split and subtitle markup removed;
- **Speakers found**: each label in the file, its number of passages, and who it **Will show as**:
  matched by name, mapped before, remembered from the series, or **Not mapped yet: choose after the
  import**;
- the first passages, as they will be stored.

When the file cannot be imported at all (not a text file, an unknown format, invalid JSON, no
passages, too large, unreadable times), the dialog says **This transcript cannot be imported**, lists
the errors with their lines, and offers no **Import** button. Fix the file or choose its format,
then preview again. Changing the file, the text, the format or the time shift clears the report.

**Import** stores the passages and marks the meeting **Held**. If some speaker labels are not mapped
to anyone, the [Speakers](#speakers) screen opens next, so you can say who they are. Issue keys
spoken in the transcript, such as `ACME-14`, are linked to their issues of the same project (see
[Issue keys in a transcript](meeting-passages.md#issue-keys-in-a-transcript)).

![The import dialog with a preview and a warning](../../assets/img/meeting-import-preview.webp)

### A meeting that already has a transcript

When the meeting already has a transcript, the preview asks what to do with it:

- **Replace it**: the new passages take the place of the old ones. The old edit history's text is
  permanently deleted. Import dates and authors, and the fact that text was redacted, stay.
  A legal hold keeps the transcript and its history; old history it kept goes when the hold is cleared.
- **Add these passages after it**: the new passages are numbered after the old ones, which stay as
  they are. Use **Shift times by** so their times continue those of the first file.

Two cases ask you to confirm, each with its own checkbox. **Import** stays disabled until you tick
every one the preview shows:

- **Passages of the current transcript are linked.** Issues, pages, decisions or action items point
  at them. Replacing the transcript removes those links: tick **Remove the links to these
  passages**. Adding after it keeps them, so this one is not asked then.
- **Parts of this transcript were redacted.** Importing brings the file's text in again, including
  what was hidden: tick **Bring the redacted text back** (see
  [Redacted text](meeting-review.md#redacted-text)). That works like undoing the redaction, so only
  an instance administrator signed in in a browser can do it; anyone else sees why and no **Import**
  button, whether replacing or adding after it.
- **Redacted text of this transcript was purged.** The purged words are gone for good, so nobody can
  import a transcript into this meeting any more, administrators included, whether replacing or
  adding after it. The dialog says so and offers no confirmation and no **Import** button (see
  [Purging redacted text permanently](meeting-review.md#purging-redacted-text-permanently)).

Ticking one never confirms the other. Through the REST API or an agent the two are separate flags,
`force_links` and `force_redactions`; an import that lacks one is refused with `409`, and the error
names the flag it needs (both when both apply). A flag is a confirmation, not a right: an import
into a meeting with redactions through an API key, an agent or a login token is refused with `403`
(`transcript_redactions_forbidden`) whatever the flags say, and the refused attempt is recorded in the
security audit log (`meeting_transcript_import_refused`). Replacing a transcript purges the redactions
of its old passages. The meeting still counts as redacted, so the recording keeps its access restrictions
and an administrator can import again with the same confirmation.
Once a redaction was purged by hand, or a person was erased, every import is refused with `403`
(`transcript_purged_redactions`), from anyone, administrators in a browser included, in either mode
and whatever the flags, and an agent's dry run gets the same answer. Refused imports are audited as
above. A speech service transcript that comes back for such a meeting, or was waiting for an import
when the purge ran, is not kept: its job ends **Failed** with `transcript_purged_redactions`.

![The import dialog asking to replace a linked transcript](../../assets/img/meeting-import-links.webp)

Agents import transcripts too, with a dry run first (see [Meetings and AI agents](#meetings-and-ai-agents)),
and the REST API takes files at `/api/v1/projects/ACME/meetings/12/transcript/` (with `preview/` for
the report alone).

## Speakers

A transcript names its speakers by labels such as `SPEAKER_01` or "Alex". **Speakers**, on the
**Transcript** tab, opens the screen that says who each label is
(`/projects/ACME/meetings/12/speakers/`). It also opens after an import that leaves labels unmapped.

Each row shows:

- the **Label in the transcript**, marked **Not mapped** until someone chooses;
- the number of **Passages**;
- a **Sample**: the first passage, with **Play from** and its time when there is a recording, and a
  link to the passage;
- **Mapped to**: the person, and how they were chosen: **Matched automatically**, **Remembered from
  the meeting series**, **Mapped by** a person, **Mapped by** an agent **on behalf of** a person, or
  mapped through an API key. A mapping made with someone's own API key shows **Mapped by** that person.

To map a label, pick a person in its row. The list offers the meeting's **Participant**s, project
**Member**s and **Guest**s, plus:

- **New external person**: adds someone without an account to the project and maps the label to
  them in one step (or reuses a guest of that name you can see);
- **Nobody (not one of these people)**: for a label that is no one in particular.

The row saves as soon as you pick. Mapping changes only the name the transcript shows instead of the
label: the text never changes, and a mapping gives nobody access to the meeting. People who may only
view meetings see the screen read-only. On a phone, the rows become cards.

When the meeting belongs to a [series](meeting-series.md#remembered-speakers), a label you map by hand
is remembered and mapped by itself at the series' next import.

![The speakers screen](../../assets/img/meeting-speakers.webp)

![The speakers screen on a phone](../../assets/img/meeting-speakers-mobile.webp)

## Recording

The **Recording** section, at the foot of the **Transcript** tab, is shown to people who manage
meetings:

- **Audio or video file** and **Upload** add a recording: MP3, M4A, MP4, Ogg, WAV or WebM, up to 500 MB
  (an operator can change the limit, see [Configuration](../install/configuration.md)). A progress
  line shows the upload. A file that is too large is refused in place, before it is sent.
- **Replace with another file** uploads a new recording in place of the old one.
- **Delete recording** asks first. The transcript and its times stay, and the page says when the
  recording was deleted.

The type is told from the file's content, not from its name. Specivo plays the file as it was
uploaded and never transcribes it on its own. An upload that turns out not to be a recording with sound (an
unreadable file, or a video without audio) is deleted at once, and the meeting says the recording was
deleted. A project setting can delete recordings a set number of days after the meeting
(`meeting_media_retention_days` in the project REST API; 0, the default, keeps them); the transcript
always stays. While a meeting is on [legal hold](../install/configuration.md#legal-hold), its recording
cannot be deleted or replaced.

![The Recording section of a meeting](../../assets/img/meeting-recording.webp)

### The player

With a recording, a player sits at the top of the **Transcript** tab, with a bar under it:

- **Play** / **Pause** and **Back 5 seconds**;
- **Speed**, from 0.75× to 2×;
- the current time;
- **Follow playback**: the passage being played is highlighted, and with this on it is also scrolled
  into view.

Each passage has a play button with its time (**Play from 0:14**): it plays the recording from that
passage. A plain click or tap anywhere else on a passage row does the same, as the hint under the
player says (**Click a row to jump**); a click also selects the passage (see
[Selecting passages](meeting-passages.md#selecting-passages)). The row does not jump in review mode,
on a link or button inside the row, with Shift, Ctrl, Cmd or Alt (Option) held (Shift+click and
Ctrl+click or Cmd+click select passages without moving the player), and while you are selecting
words: a drag or a double click selects them and does not jump.

While the recording plays, the passages show where you are, and the key under the player explains the
marks:

- **Played**: the passages before the one playing; their text is faded and their play button has a
  check mark;
- **Now playing**: the passage at the playback position, with a filled play button;
- **Upcoming**: the passages after it, as they normally look.

The page scrolls as usual; the player stays at the top of the window while you read on.

When passage times are shifted to match the recording, the player says so. A recording the browser
cannot play gets a **Download it** link instead. A recording that made the file checker (ffprobe) crash is never played, for anyone: the page
says "The recording could not be checked safely, so it can only be downloaded." and offers
**Download it**. A recording kept elsewhere can be linked as the meeting's recording URL (through
the API); the details panel then shows **Open recording**.

Everyone who may open the meeting can play the recording, except while its transcript has
[redacted text](meeting-review.md#redacted-text) or after a person who spoke or took part in it was
[erased](../install/configuration.md#erasure-requests): then only administrators and people who may manage the
project can, signed in with a browser.

### Transcribe or convert with the speech service

When the instance has a [speech service connection](../integrations/speech-service.md) and the project
opted in, people who manage meetings can send a meeting's recording to the service:

- **transcribe** turns it into a transcript. A meeting without passages gets the passages at once,
  as an unverified transcript: each passage's history says it came from a transcription, and who asked
  for it (the agent and the person it acted for, when an agent asked). A meeting that has passages by
  then keeps them; the page says a transcript from the speech service is ready to import, and
  **Review and import** opens the usual [preview](#the-preview), to replace the transcript or add the
  new passages after it. A waiting transcript is dropped after seven days.
- **convert** makes a playback copy (WAV) that every browser plays. The copy becomes the meeting's
  recording and the original is kept; with the project's setting `replace_original` the original is
  deleted once the copy has been checked, unless the meeting is on legal hold then. Deleting the
  recording deletes both. A recording that
  already is a copy is not converted again (`already_converted`).

On the meeting page the details panel has a **Speech service** part. Everyone who may open the
meeting sees the newest job of each kind with its status (**Waiting to start**, **Running**,
**Transcript imported**, **Transcript ready**, **Copy stored**, **Failed** and so on); the status
updates by itself while a job runs, without reloading the page. People who manage meetings also
get **Transcribe** and **Convert**. When the service would refuse a job, the button is replaced
by the reason, for example "This meeting has no uploaded recording." For a
[restricted meeting](#restricted-meetings) the button asks first: the dialog names the service's
host and its processing policy, and **Send the recording** sends it.

When a transcript comes back for a meeting that already had passages, the status says
**Transcript ready** and **Review and import** opens the [preview](#the-preview).
**How was this transcript made**, under the status, shows for a transcript the service made: when
it was made, who asked (an agent and the person it worked for, or "started on its own" for an
automatic transcription), the models the service used, the language setting and the service's
warnings. Who asked is named as on the [History tab](meeting-review.md#the-history-tab): only for
members of the project and administrators, and only people they may see in the user list; other
readers of a public project see "a project member" (or "an agent"). The models, the warnings and the
service's error text of a failed job are shown only to people who manage meetings.

Jobs can also start through the REST API
(`POST /api/v1/projects/ACME/meetings/12/speech/transcribe/` or `.../speech/convert/`) or the MCP
tool `specivo_meeting_speech`; `GET .../speech/` says whether a job can start, and why not, and lists
the meeting's jobs. Its `error_message`, `warnings`, `models` and `delivery_note`, and the service's
host (`availability.service_host`), are filled in only for readers who manage meetings (an agent
only while the person it works for does too); who asked is given by id (`requested_by_id`,
`on_behalf_of_id`), and only to members of the project and administrators, others get null. Whoever asked is notified when a job ends. Only one job of each kind runs per
meeting.

Only the recording is sent, under a generic file name. The meeting's title, its participants,
speaker names and the project are never sent. The file itself is sent as uploaded, so tags a
recorder wrote into it (a title, names) go with it. After each job, Specivo deletes the job and the file
at the service and keeps the service's deletion receipts with the job.

A job is refused (and nothing is sent) when:

- the project has not opted in, or the connection is off (`speech_not_enabled`, `speech_not_available`);
- the service may send recordings to remote vendors and the project does not allow that
  (`remote_not_allowed`);
- the meeting has no recording, its recording is download only (`media_download_only`) or was not
  checked (`media_not_checked`), or its transcript has
  [redacted text](meeting-review.md#redacted-text) (`redacted_meeting`);
- the meeting is [restricted](#restricted-meetings) and you are not one of its participants, or you
  did not confirm sending it (`confirm_restricted`). The confirmation is a person's, signed in to the
  browser: an agent, an API key or a login token is refused (`person_confirmation_required`), so the
  MCP tool never sends a restricted meeting. Restricted meetings are never sent on their own either.

A recording still being checked is sent once its check has passed. These checks run again when the
file is sent, after it is uploaded and when the result comes back: a person who lost access to the
meeting in the meantime gets nothing sent or stored, and the service is cleaned up all the same. A job
of a meeting deleted meanwhile is ended, and the service is cleaned up too.

#### The project's speech setting

People who manage the project set it under **Settings → Meetings → Speech service**. The tab is
there only while the instance's speech connection is on. Next to **Allow remote vendors** the page
says what the service's processing policy is: when the service processes recordings on its own
hardware only, the setting has no effect until its operator allows remote vendors; when it may use
remote vendors, every job of the project is refused without it. Choosing **Delete the original**
after a conversion asks you to confirm before it is saved.

Through the API the setting is `speech` in the project REST API (`PATCH /api/v1/projects/ACME/`), all
off by default:

| Field | What it does |
|---|---|
| `enabled` | The project may send recordings to the speech service. |
| `allow_remote_vendors` | Allows a service whose operator lets it use remote vendors. Without it such a service is refused. |
| `auto_transcribe` | Every new recording of a meeting that is not restricted is sent for a transcript. |
| `language` | `auto`, one language code (`en`, `th`) or two. |
| `diarization` | `preferred` (tell the speakers apart) or `off`. |
| `playback_copy` | `keep_original` or `replace_original`. |

Only a person signed in to the browser can switch `enabled`, `allow_remote_vendors` or
`auto_transcribe` on, or set `playback_copy` to `replace_original`; an API key or login token is
refused with `api_key_not_allowed` (it may switch them off).
Every change is recorded in the [audit log](../install/audit-log.md).

## Meetings on the calendar and in feeds

Meetings appear on [My calendar and the project calendar](../getting-started/calendar.md), with
their own colour and icon and a **Meetings** filter. My calendar shows the meetings you take part in.
A meeting shows at its own time, in your time zone; a [series](meeting-series.md) shows each of its
next meetings, without the cancelled ones.

[Calendar feeds](../getting-started/calendar-feeds.md) include meetings too:

- A meeting is one event, with its location and a link back to Specivo. Agendas, notes and
  participants are never in a feed.
- A series is one repeating event, in the series' time zone, with cancelled and moved meetings
  taken into account.
- A restricted meeting reaches a feed only when the feed's owner takes part in it or created it.
  This applies to administrators too.

## Reviewing proposals

An AI agent connected over MCP can read a transcript and **propose** what the meeting produced: a
summary, decisions, action items, and links from passages to issues and pages. Each proposal names the
passages it comes from. A proposal changes nothing until a person accepts it.

People who manage meetings find the proposals on the **Summary and outcomes** tab, under
**Proposals to review**, grouped by kind. While some are open, the section is at the top of the tab;
with none open, it sits below the decisions and action items. The tab's label shows how many are
open. Each proposal shows:

- its text: the summary, the decision's title, statement and reason, the action item with its assignee
  and due date, or the issue or page a link points to;
- its source passages, as small `p12` links. Selecting one opens the transcript at that passage and
  plays the recording from there (when the meeting has one). A quote, when the agent sent one, is shown
  under the text;
- who proposed it, for example "Proposed by claude-code on behalf of alex".

![Proposals to review: a summary, a decision, an action item and a link, each with its source passages](../../assets/img/meeting-proposals.webp)

For each one you can:

- **Accept**: the summary becomes the meeting's summary, a decision is recorded from its passages, an
  action item is added, or the link is made. It joins the lists below and says who proposed it and who
  accepted it ("..., accepted by priya").
- **Edit and accept**: opens a form with the proposal's fields. Change what you need and select
  **Accept**; the edited version is stored, and the proposal keeps what was first proposed. For an
  action item, **Also create an issue from it** creates the issue in the same step.
- **Reject**: the proposal leaves the list. Rejected proposals stay under **Rejected**, which you can
  open below the list.

**Accept all**, next to the decisions, action items or links (when more than one can be accepted),
accepts every proposal of that kind on the page after you confirm. Proposals that arrived after you
opened the page stay open, so you only accept what you have seen. The summary has no **Accept all**:
there is one summary per meeting.

A proposal cannot be accepted when its passages changed after it was proposed (a new transcript was
imported, or a cited passage was deleted), or when a cited passage was redacted since. It says so and
offers **Reject** only; ask the agent to propose it again. When something else stops an accept (another
person decided it first, or the issue a link points to is gone), the reason is shown next to the
proposal and nothing is changed.

Everything happens on the page without reloading it, and it works from the keyboard: after each
action the focus moves to the message that says what happened.

People who can open the meeting but do not manage meetings see the accepted summary, decisions and
action items, with who proposed and accepted them, and no proposals.

### Where proposals come from

Proposals come from an agent connected over [MCP](../ai-agents/index.md) with the `meetings` toolset.
The agent reads the meeting and its transcript and sends its proposals with the
`specivo_meeting_proposals` tool (`op="propose"`), or through
`POST /api/v1/projects/{key}/meetings/{n}/proposals/`. Every cited passage must exist and a quote must
be copied exactly from those passages; anything else is dropped and reported back to the agent. An
agent acting for a person can propose only where that person manages meetings and may open the meeting.

An agent can also list proposals, and accept or reject them, but only when the project allows agents to
confirm (**Let agents confirm links** in the project settings), and never a proposal it made itself.
Specivo itself does not run a model to propose for a meeting in this version.

## Meetings and AI agents

The [MCP server](../ai-agents/index.md) has a `meetings` toolset (add it with `?toolsets=core,meetings`
on the MCP address, see [Connecting an AI client](../ai-agents/connecting.md#choose-toolsets)). With it,
an agent can list and show meetings, read a transcript a page at a time, create and update meetings,
import a transcript (as a dry run first), map speakers, correct passages, and link passages to issues
and pages. Transcript text reaches the agent as data, never as instructions. The full list is in
[What agents can do](../ai-agents/capabilities.md).

Only a signed-in person can mark a transcript verified or redact text; API keys and agents cannot.
Otherwise agents follow the same rules as people, and an agent acting for a person sees only the
meetings that person may open.

Meetings are also part of the [link graph](../wiki/history-linking.md#the-project-link-graph) and of
the context pack agents read; see
[Meetings in the link graph](meeting-passages.md#meetings-in-the-link-graph).

## What's next

- [Reviewing a transcript](meeting-review.md) — correct passages while you listen, and mark the
  transcript verified.
- [Citing meeting passages](meeting-passages.md) — link what was said to issues and pages, and record
  decisions and action items.
- [Meeting series](meeting-series.md) — recurring meetings with an agenda built from what is still
  open.
