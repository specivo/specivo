---
description: Finding issues in Specivo — the filterable issue list, the board view, and hybrid keyword-plus-semantic search across issues, wiki, comments, attachment descriptions, meetings, and chats.
---

# Finding issues

There are three ways to get to the issue you want: the **list**, the **board**, and **search**. Pick
whichever matches what you're doing.

![The issues list](../../assets/img/issues-list.webp)

## The issue list

The **Issues** list shows every issue in the project as rows, with columns for the key (like `ACME-42`),
subject, tracker, status, priority, and assignee. **Filter** the list to narrow it down with the bar
above it, and click any row to open the issue.

- **Status**, **tracker** and **priority** are drop-down lists.
- **Assignee**, **tag** and **release** are search fields: type a few letters of a name, a tag or a
  release, then pick a suggestion with the mouse, or with the arrow keys and <kbd>Enter</kbd>.
  <kbd>Esc</kbd> closes the suggestions. The list reloads with the filter applied.
    - **Assignee** suggests the people issues in this project can be assigned to, by login or display
      name, plus **Me** (whoever opens the link) and **Unassigned**.
    - **Tag** suggests this project's [tags](../projects/tags.md). It appears once the project has a
      tag.
    - **Release** suggests the project's [versions](../projects/versions.md), including versions other
      projects share with it. Open releases come first. **No release** finds the issues that have no
      target version yet.
- A chosen value shows as a chip. Click **×** on the chip to remove that filter and keep the rest.

Filters are part of the page address (`assigned_to_id`, `tag_id`, `fixed_version_id`, …), so you can
bookmark or share a filtered list, and the **List** / **Board** switch keeps them. Visitors who are
not signed in can browse a public project's issues but get no assignee, tag or release filter.

### List or Board: Specivo remembers your choice

The project's issue list opens in the view you chose last, **List** or **Board**. The choice is saved
when you click **List** or **Board**, and one setting covers all projects. The **Issues** link in the
sidebar, the breadcrumbs and saved filter tabs open your saved view. A link with `?view=list` or
`?view=board` shows that view without changing your saved choice, so a shared link shows what the sender
saw. Visitors who are not signed in see the view in the link, or the list, and nothing is saved.

### Pages

Lists show the rows on the page, for example **26–43 of 43 · Page 2 of 2**, and a pager when there is more
than one page; where a list offers several page sizes, a **Show** choice sits beside it. The page number is in the address (`?page=2`, plus `per_page` when you pick a
page size), so you can bookmark or share a page; page 1 and the default size are left out. Your filters
stay on every pager link, and a new page size starts again at page 1. A link to a page past the end of
the list says so and links to the last page (**Go to the last page (12)**). Addresses that still use `offset` and `limit` open
page 1.

The list counts matching issues up to 1,000. Past that it shows **1000+** (for example
**1–25 of 1000+**), and the pager offers the pages up to there; each later page you open counts a
little further, so **Next** keeps working. Narrow the filters to get an exact count.

!!! tip "Filter by metadata or tags"
    If your project defines [metadata](../metadata/index.md), you can filter the list by a metadata
    `key=value` match. The value is compared as text, so `severity=3` matches the number 3 and
    `regression=true` the value true. For array fields, the filter matches when the array *contains*
    the value — for example, every issue whose `branches` includes `release/1.2`. You can also filter by
    [tags](../projects/tags.md) from the search page — clicking any tag chip jumps straight there.

### Paging through the REST API

`GET /api/v1/projects/{key}/issues/` takes the list's filters and `sort`, and pages with a cursor:

1. Ask for the first page: `?status=all&sort=priority_id:desc&limit=100`.
2. The answer carries `next_cursor`. Ask again with the same filters and sort plus
   `cursor=<next_cursor>` for the next page.
3. The last page has `"next_cursor": null`.

Every page costs the same, however deep, and issues created while you page don't push others onto
the next page or make them appear twice. The cursor belongs to its sort: with another `sort` it is
refused (`422`, field `cursor`). Treat it as opaque. An issue whose sort value changes while you
page (sorted by `updated_at` and edited meanwhile) can be skipped or returned twice.

`offset` still works up to 1,000 for short lists; a larger offset, or an offset together with a
cursor, is refused (`422`, field `offset`). Counting stops one issue past 1,000 matches, or one
past the end of the requested page when that lies further (`offset` + `limit`): then `total_count`
is that number and `total_is_lower_bound` is `true`, meaning more issues match. Page until
`next_cursor` is `null` rather than up to `total_count`.

The cursor carries the sort values of the page's last issue (its subject, when you sort by
subject), encoded but not encrypted, and is at most 16,384 characters long.

## The board

The **board** view lays issues out as cards in lanes, one lane for each [status](statuses-workflow.md).
It's the quickest way to see *where everything stands* at a glance, and issues move across the lanes
as their status changes. You can change a status by dragging a card to another lane.

The board uses the same filters as the list, so you can, for example, look at one release or one
person's work as a board. The board also updates by itself when others make changes. See
[Working with the board](board.md).

## Search

Press <kbd>⌘K</kbd> (<kbd>Ctrl+K</kbd> on Windows/Linux) anywhere in Specivo to jump to search and start typing.

![Search](../../assets/img/search.webp)

Specivo uses **hybrid search** — it combines exact **keyword** matching with **semantic** (meaning-based)
matching, so it finds the right work even when the wording differs. (The semantic half needs an
embedding model that your administrator has installed; see below.) Search "auth flow" and it can still
surface an issue you wrote about the "login sequence". It searches across:

- issues (subjects and descriptions)
- wiki pages
- comments
- attachment descriptions
- [decisions](../wiki/decisions.md)
- what was said in [meetings](../projects/meetings.md) and written in recorded
  [chats](../integrations/chat-sources.md)

Administrators can also find files attached to issue comments under **Attachments**.
The hit shows the filename and the parent issue's project.

### Filter by project

Use **Filter by projects** beside **Filter by tags**. Type a project name or key and pick a suggestion.
Pick more than one project to see results from any of them. Search opened from a project starts
with that project selected. Remove a project's chip to drop it from the selection, or remove all
project chips to search across everything you can read. The page address keeps the selection so
you can bookmark or share it. Search uses the first 50 project keys in the page address.
Tags apply to issues and wiki pages. Adding a tag from **Comments**, **Attachments**, **Decisions**,
**Meetings**, or **Chats** switches the search to **All**.

For REST, use `project_key=ACME` for one project, or repeat the list parameter as
`project_keys=ACME&project_keys=OPS`. A comma-separated value also works. In MCP, call
`specivo_search(query="login", project_keys=["ACME", "OPS"])`. The project filter applies in each
search mode and follows the same visibility rules as an unfiltered search. REST and MCP accept
up to 50 project keys per search and return a validation error for longer lists.

### Meetings and chats

A result from a transcript or a chat shows who said it, when, and the words. Consecutive passages
of one speaker count as one result; in a chat, a pause of more than five minutes starts a new one.
**From an imported file** next to the time means that somebody
[imported](../integrations/chat-sources.md#import-older-history) at least a part of it and the chat
itself has not confirmed it.
A meeting result opens the transcript at that passage, and a chat result opens the chat at
that message.

You find only what you may open: a chat that is limited to its members appears in nobody else's
results or counts. Redacted and deleted words are gone from search at once. Visitors who are not
signed in get no results from meetings and chats.

The **Meetings** and **Chats** tabs of the search page show only those results. A tab has a count
only when the current search looked for its type; **All** looks for every type.

Without a date, search covers the **last 12 months** of meetings and chats. The search page says so,
and the REST answer has `"window": "12m"`. To look further back, give a date over REST or MCP. Both
take these filters, and any of them leaves only meetings and chats in the results:

| Filter | Finds |
|---|---|
| `scope` | `conversations` (both), `meetings` or `chats`. `all` includes them |
| `kind` | `meeting` or `chat` |
| `speaker` | What one person said: a login, a name as the conversation shows it, or `me` |
| `client` | Chats held with this client, by its key, and meetings one of its external participants took part in |
| `conversation` | One conversation: `chat:ACME/7` or `meeting:ACME/12` |
| `thread` | One thread of a chat, by the number a result gives as `thread` (REST only) |
| `date_from`, `date_to` | When it was said: a date (`date_to` includes that day) or a date and time, in your time zone; UTC over MCP |

For example, `GET /api/v1/search/?q=invoice&speaker=me&date_from=2026-01-01`. Issue and tag filters
cannot be combined with them. A name, client or conversation you may not see gives an empty
result, as one that does not exist does.

!!! tip "Search by issue key"
    Type an issue key such as `ACME-42` (in any case) to put that issue at the top of the results, in
    any search mode. A key the issue had before it was [moved](updating.md#move-an-issue-to-another-project) to another project, or
    under a project's old key after a rename, finds it too. Below it you get the issues, comments,
    and wiki pages that mention the key. Keys from other trackers that appear in your text, like
    `DO-8795`, are found the same way. You can add other words too: `ACME-42 login` finds what
    mentions both.

!!! tip "Search by an imported issue's old number"
    An issue [imported](../install/importing.md#old-ticket-numbers-keep-working) from another tracker keeps the
    number it had there. Type it with its hash, such as `RT #123` or `#123`, or as a key such as `PROJ-7`, in
    any search mode, to put that issue at the top of the results. A number on its own, like `123`, is searched
    as ordinary text. Several issues can answer, if they came from different trackers.

!!! tip "Search by a mirrored GitHub issue's number"
    An issue mirrored from GitHub is found by the reference GitHub shows, such as
    `example-org/widgets#8`, and by its number with a hash, such as `GitHub #8` or `#8`. As with other
    references, only issues you may see answer.

!!! note "Semantic results not showing up?"
    Semantic search relies on an embedding model and an index that the operator sets up on the server.
    Until that's in place, keyword search still works — you just won't get the meaning-based matches.
    Keyword search finds what you save straight away; meaning-based matches follow a few seconds
    later, once the server has processed the change. Operators: see
    [Semantic search and embeddings](../install/semantic-search.md). See
    [Troubleshooting](../reference/troubleshooting.md) if results look thin.

## Picking an issue by key or subject

Fields that ask for an issue (linking a decision, the **Issue** filter of time and AI usage reports,
a meeting series' standing topics, `GET /api/v1/issues/autocomplete/`) suggest issues as you type:

- A key, whole or begun, in any case: `ACME-12` or `acme-12` suggests `ACME-12` first, then the
  `ACME` issues whose number starts with 12 (`ACME-120`, `ACME-1234`). The project part may be the
  start of a key: `ac` or `ACME-` lists the issues of the projects whose key begins that way, and
  `ACM-1` combines both. A number on its own, such as `12`, looks in every project you can see.
- Words from the subject, from **three characters** on: `csv` finds *Export to CSV*. One or two
  characters match keys only.

After an exact key, the most recently updated issues come first. You only get issues you may see.
