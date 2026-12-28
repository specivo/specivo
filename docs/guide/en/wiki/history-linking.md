---
description: Wiki version history, one-click revert, soft-delete to trash and restore, cross-linking pages with [[Page Name]] and other projects' pages with [[KEY:Page Name]], backlinks ("Linked from"), the project link graph, and how wiki and issues connect.
---

# History & linking

The wiki keeps a complete record of how every page changed, and it ties pages to each other — and to
your issues — so knowledge stays connected instead of scattered.

## Version history

Every time a page is saved, Specivo stores a **version** with its author and the optional edit comment.
Open a page's **History** to see the full list of versions in order.

![A wiki page's version history](../../assets/img/wiki-history.webp)

From the history you can:

- **View a past version** to read the page as it was at that point.
- **Compare** versions to see what changed between two saves.
- **Revert** to an earlier version with one click. Reverting doesn't erase anything — it creates a
  *new* version whose content matches the old one, so the revert itself is recorded in the history too.

This is why edit comments matter: a list of dated, commented versions tells the story of a page at a
glance. See [Creating & editing pages](editing.md#every-save-is-a-new-version).

## Delete and restore

Deleting a wiki page is a **soft delete** — the page moves to the wiki's **trash** rather than being
destroyed, and you can **restore** it from there with its history intact. Both need the
**Delete wiki pages** permission (see [Roles](../install/roles.md)); without it, the page shows no
**Delete** button and the wiki shows no **Trash** link. The trash and restoring from it also need
**View wiki**, over the API and MCP too.

To delete a page, open it, click **Delete** and confirm. You land on the list of all pages. The Home
page has no **Delete** button: every wiki keeps one.

If the page has subpages, the dialog asks what happens to them:

- Leave **Also move its subpages to the trash** unticked and only the page goes. Its direct subpages
  move up one level, under the deleted page's parent (or to the top level), and stay in the wiki.
- Tick it and the whole branch goes to the trash with the page.

To restore a page, open **Trash** — on the list of all pages, or at the bottom of the **Pages** panel
on any page — and click **Restore** next to it. The subpages that were deleted together with it come
back too, in their old places. If another page has taken the deleted page's address (its slug) in the
meantime, the restore is refused: rename or delete that page first.

Pages stay in the trash for **90 days**. After that, the worker deletes them for good, once a day:
the page with its whole history, its comments, its tags and its attachments (the files too). It can't
be restored after that. A subpage that went to the trash later stays until its own 90 days are up.
The administrator sets the period with `WIKI_TRASH_RETENTION_DAYS` (see
[Configuration](../install/configuration.md)); `0` keeps the trash forever.

!!! warning "Deleting moves a page to trash, then removes it"
    A deleted page disappears from the wiki and from normal navigation, and any `[[links]]` pointing to
    it will no longer resolve until it's restored. Restore it from the trash if you removed it by
    mistake, before the retention period runs out. Until then the page and its files are still stored,
    so deleting is not an immediate wipe either.

## Cross-link pages

Link one wiki page to another with double brackets:

```text
See the [[Release Process]] page before you deploy.
```

`[[Page Name]]` renders as a link to that page. Because slugs are
[normalized](index.md#slugs-are-normalized), the link resolves whether you write `[[Release Process]]`,
`[[release-process]]`, or `[[Release_Process]]` — they all point to the same page. You can link by the
page's title or by its slug.

### Link to another project's wiki

Put the other project's key and a colon in front of the page name:

```text
The speech service is described in [[OPS:Service Design]].
See [[OPS:Service Design|the design of the speech service]] for the details.
```

In the wiki editor, type `[[` followed by a title to see matching pages in the current wiki.
Type a project key and colon, such as `[[OPS:Run`, to search that project's wiki. Pick a
suggestion with the mouse or use the arrow keys and <kbd>Enter</kbd> to insert the link.
Suggestions include only pages you may read.

`[[KEY:Page Name]]` links to the page in project `KEY`'s wiki, and `[[KEY:Page Name|text]]` shows
*text* instead. The key may be written in any case, and the old key of a renamed project still works.
Such links count like any other: the page shows the link under **Linked from**, and agents see it in
both directions.

If the part before the colon is not a project key, the whole text is a page name of the current wiki,
so a page called `[[Q3: Plans]]` keeps working. Such a link counts in the link graph once the page
exists; while it does not, it is not listed among the broken links.

For people who may not read the other project's wiki (they are not a member, or its wiki is switched
off), the link reads exactly as if no project had that key: as a page name of the current wiki.
Specivo never tells them whether that project or its page exists: their **Linked from** lists, link
graph and broken-link figures show the link the way their page does, as a link to that page of the
current wiki when it exists, and not at all otherwise.

You can also write a page's reference as plain text, `wiki:OPS/service-design` (the form AI agents use);
it becomes a link to that page as well.

Double brackets inside code (a code block or `` `inline code` ``) or inside a raw HTML block are shown as
you wrote them, not linked, and they do not count as links in a page's **Linked from** list or in the
project's link graph. That lets you document the `[[...]]` syntax itself without creating dead links.

!!! tip "Build a web, not a pile"
    Cross-linking is what turns a folder of pages into a knowledge base. Link from an overview page down
    to its details, and from detail pages back up — readers (and AI agents) follow the trail instead of
    hunting.

## How wiki and issues connect

Wiki pages and issues live in the same project and surface together in **search**. Press <kbd>⌘K</kbd> (<kbd>Ctrl+K</kbd>)
anywhere and Specivo searches issues, wiki pages, comments, and attachment descriptions at once — by
keyword *and* by meaning. A decision you wrote on a wiki page turns up next to the issue that prompted
it. See [Finding issues](../issues/finding.md).

To tie a specific issue and page together, write the issue's key (`ACME-42`) on the wiki page and
`[[Page Name]]` in the issue's description or a comment. The two halves of a piece of work — the
*what* in the issue and the *why* in the wiki — stay one click apart, and each side lists the other:

- the issue's **Relations** tab has a **Mentioned in** section with the wiki pages, issues and comments
  that mention it (see [Relations](../issues/relations.md#mentioned-in));
- a wiki page has a **Linked from** section at the bottom. Open it to see the pages, issues and
  comments that link to the page.

To link to a page of **another project's** wiki, write `[[OPS:Runbook]]` (see
[Link to another project's wiki](#link-to-another-projects-wiki)). An ordinary Markdown link to a page's
address, such as `[Runbook](/projects/OPS/wiki/runbook/)`, counts too, and so does a full `https://`
address of your Specivo. Links to issues (`/issue/ACME-42/`) and attachments work the same way.

Both lists only show what you can open yourself: a private issue, a private note, or a page in a wiki
you can't read is left out, never shown with its title hidden. AI agents see the same links in
`specivo_show_issue` and `specivo_read_wiki`, and can follow them further with `specivo_get_links`
(see [What agents can do](../ai-agents/capabilities.md)).

## The project link graph

Specivo keeps track of every link written in a project's wiki pages, issue descriptions and comments,
and updates it within seconds of each save. Project managers find it in **Project settings → Search**,
in the **Link graph** card:

- how many links there are, by kind (wiki links, issue mentions, attachment links) and by where they
  are written, next to the project's relations, parent links and attachments;
- how many links point at something that doesn't exist yet, with the most common ones (a misspelled
  `[[page]]` or an issue key that was never created) — only from texts you can read;
- when the graph last changed, and the result of the last full rebuild;
- **Last rebuilt:** with the date and time of the last full rebuild in your timezone. A project that has never been rebuilt shows **Not indexed yet — rebuild queued**.

Projects whose graph was never fully built are rebuilt automatically. An hourly background task
queues a rebuild for each such project (at most 50 per run, never while one is already queued or
running), and the card shows it as a normal running rebuild started by **automatic backfill**. A
rebuild counts as done even when some texts failed, so a text that keeps failing does not start a
new rebuild every hour; the failures show in the last result. This needs the background worker and
scheduler to be running.

**Rebuild link graph** re-reads every text of the project and links what can be linked. You rarely need
it: imports rebuild the graph themselves. Use it after a large data import from outside Specivo, after
an upgrade that changes what counts as a link, or when links look out of date. The rebuild runs in the
background with a progress count, and only one runs per project at a time. It skips the texts that have
not changed since their links were last built (unless they link to something missing, name a key or
page that did not exist yet, or link to a page or issue that changed since), and a
rebuild that stopped part-way resumes where it stopped the next time you start it. From the command
line, `make rebuild-links` (or `make rebuild-links PROJECT=ACME`) does the same; add `ARGS=--force` to
rebuild every text and `ARGS=--restart` to start from the beginning. See
[Long-running maintenance jobs](../install/configuration.md#maintenance-jobs).

Tags, versions, sprints, assignees and the values of some metadata keys are part of the graph too,
for AI agents: see [Navigating the link graph](../ai-agents/capabilities.md#navigating-the-link-graph).

## Seeing the graph

The links can also be seen as a picture:

- an issue has a **Graph** tab, next to **Relations**;
- a wiki page has a **Graph** section at the bottom, under **Linked from**;
- a project has a **Graph** page in its menu, with the project's most linked issues and wiki pages
  and the links between them.

On an issue or a page, the graph shows the item (drawn larger), what it links to and what links to it,
and one step further. Issues, wiki pages, commits and pull requests, attachments and missing targets
(a `[[page]]` or issue key that does not exist) each have their own colour; the legend under the graph
names them. Under **Show links**, tick or untick kinds of link: wiki links, mentions, relations, parent
and children, links to files, attachments, commits and pull requests are shown at first. Ticking
**Tags**, **Components**, **Versions**, **Sprints**, **Assignees** or **Clients** adds them as small diamonds with
the number of items they hold. **Concepts (AI)** is off at first too: it adds the concepts that a
project's AI provider found in its issues and pages (see
[Concept extraction](../projects/index.md#concept-extraction-ai)), and is empty while that is off.
**Accepted suggestions** are the typed links made from [suggestions](#possibly-related-suggested-links).
**Meetings and chats** shows the [meetings](../projects/meetings.md) an issue or page was discussed in, and the
meetings held for a version or sprint (see
[Meetings in the link graph](../projects/meeting-passages.md#meetings-in-the-link-graph)). It also
shows the chats whose messages are linked to the item, as speech bubbles: "discussed in", or
"requested in" for an issue that a client asked for there. A chat has no page yet, so clicking it opens nothing.
A chat usually covers many topics, so the graph shows the chat, and its client
when **Clients** is ticked, but not the other issues discussed in it.
Several quotes from one meeting or chat are one line in the picture, with their number ("2 quotes") in
**Links in this graph**.
You see only the chats and meetings you may open; for anyone else they are left out without a hint.

On the project's **Graph** page, **From** and **To** keep only the links made between those days
(both included), and **As of** shows the graph as it was at the start of that day: links made later
and issues and pages created later are left out, and each issue shows the status it had then. **As
of** cannot be combined with **From** and **To**: while it is filled, they are turned off. Days are read in your own time zone
(your profile setting). Links and items removed since are not brought back, so **As of** shows what
still exists and already existed then. A decision shows its status and source as they are today,
and **Supersedes** links between decisions are left out, because a supersession has no date. The
numbers on the diamonds count all their items, whatever the dates.

Click an issue, page, commit or pull request to open it. Click a diamond (a tag, version and so on) to
add its items to the graph. Drag anywhere on the picture to move it, scroll or pinch to zoom, or use the
**Zoom in**, **Zoom out** and **Reset the view** buttons over the picture. Hover over an item or a line
to see what it is. **Items in this graph**, under the picture, lists the same items as links, for
the keyboard and screen readers, with a **Show its items** button for each tag, version and so on.

![The project's Graph page](../../assets/img/project-graph.webp)

![The Graph tab of an issue](../../assets/img/issue-graph.webp)

![The Graph section of a wiki page](../../assets/img/wiki-graph.webp)

The graph shows only what you can open yourself, like the lists above. It is capped so that a densely
linked project stays readable: a read returns at most 1,000 links (the nearest ones first), and the
picture holds at most 1,500 links across all the diamonds you open. An item with thousands of links,
such as an epic with thousands of children or an issue mentioned in thousands of comments, shows as
many linked items of each kind as the read has room for, the oldest links first, with up to 20
links to each item (an issue whose seven comments mention the item still counts once). Items you
can't open never take one of those places. When the server leaves some out,
the line above the picture says so; when the picture is full it reads "The graph is full: open an
item to explore from there." A graph of more than 150 items or 600 links is laid out at once instead
of settling in an animation. **Show suggestions** adds
suggested links, drawn as dashed lines, once your Specivo suggests links between similar issues and
pages. The graph needs you to be signed in.

## Where a link came from

Every link records where it came from, and the **Mentioned in** and **Linked from** lists say it
under each row:

- **written in the text**: a key or `[[Page]]` someone wrote in a description, comment or page;
- **added by alex**: a relation or link someone made by hand;
- **added by claude-code on behalf of alex**: an AI agent made it with Alex's API key, or an agent
  account that works for Alex; **(autonomous)** when the agent works for nobody, and **on behalf of:
  unknown** when that was not recorded;
- **suggested by similarity, accepted by alex**: an accepted [suggestion](#possibly-related-suggested-links);
- **LLM, started by priya, not confirmed**: a concept the project's AI provider found (see
  [Concept extraction](../projects/index.md#concept-extraction-ai));
- **imported**, or **origin unknown** for links made before Specivo recorded this.

Names follow the user list: someone your roles do not let you see there is shown as **a person**
(for example **added by a person**). An agent working for a person sees only the names that person
could see.

The same lists show the **Concepts** the issue or page mentions, with the model's confidence. A
concept the model found is *not confirmed* until a person looks at it. If you may edit the issue (or
manage the wiki, for a page), each one has two buttons:

- **Confirm** marks it as checked: the label then says **accepted by** you.
- **Reject** removes it from the item and from the graph. It is kept hidden, so the next extraction
  run does not bring it back. Where a rejected mention is still listed, the label says **rejected
  by** whoever rejected it. Link reads over the REST API and MCP return the same in their
  provenance: `rejected_by`, `rejected_at`, and `rejected_on_behalf_of` when an agent rejected it
  for someone else. Confirming the mention later clears them.

Links made on purpose or written in a text need no confirmation and have no buttons. In the graph,
hover over a line to see the same: where the link came from, by whom, for whom, and whether it was
confirmed.

By default only people confirm. A project manager can tick **Let agents confirm links** in **Project
settings → General**; AI agents may then confirm and reject through the API, and their confirmation
is shown as an agent's (**accepted by** the agent **on behalf of** its person), never as a person's.
Only a person signed in can switch this on, and the change is recorded in the audit log. A confirm
or reject refused because the caller lacks the permission, or because the project does not let
agents confirm, is recorded in the [audit log](../install/audit-log.md) as `access_denied`.

## Possibly related: suggested links

Specivo suggests links
that nobody wrote: issues and wiki pages of the same project whose content is close to each other
and that are not linked in any way yet. They are hints, not links. You find them in two places:

- on an issue, in the **Relations** tab, under **Possibly related**;
- on a wiki page, in the **Possibly related** section at the bottom (open it to load the list).

Suggestions are listed in two groups, **Issues** and **Wiki pages**, each with its count. Every row
is marked with its type (a blue *Issue* or a green *Wiki page* label and edge) and shows the other
item, the first lines of its text (the issue description or the page content) and a score from 0 to
1, how close the two texts are. Each group lists at most ten, best first, and only items you can open
yourself; a note under the group says how many less similar ones are not shown. At most ten issues
and ten pages are suggested per item.

Most items of one project already look alike to the embeddings: they share the project's vocabulary
and the same kind of text, so even two unrelated items get a high score. A pair is therefore
suggested only when the two items are clearly closer to each other than two typical items of the
same project. Specivo checks this by comparing the two items after removing what all of the
project's items have in common. The score shown is still the plain one. A project with fewer than
10 issues and pages whose text has been embedded gets no suggestions, because there are too few
items to tell what is typical. The same minimum applies to keyword suggestions. See
[Link suggestions without an embedding model](../install/semantic-search.md#link-suggestions-without-an-embedding-model).

If you may link the two items, each suggestion has a **Link as** choice and two buttons:

- **Accept** turns the suggestion into a real link. Two issues get a normal relation (choose the type:
  **Relates to**, **Blocks**, **Duplicates**, ...), which needs the permission to manage issue
  relations. An issue and a page, or two pages, get a *typed link* from the item you are on to the
  other one: **See also**, **Documents**, **Implements**, **Decided in** or **Supersedes**. That
  needs the permission to edit the issue, or to manage the wiki for a page. A typed link is listed
  like a written link (in **Mentioned in** and **Linked from**) with its type, and is kept when the
  text is edited, because it is not written in the text.
- **Dismiss** hides the suggestion for good; it is not suggested again. It needs the same permission.

After you accept or dismiss a suggestion, any open **Context** and **Possibly related**
sections refresh to show the result.

Suggestions are recomputed when an issue or page is saved (once its text has been embedded) and for
every project each night. Pairs that are already linked (a written link, a typed link, a relation,
parent and child) are never suggested.

Project managers can change how much closer than typical two items must be with the project setting
`similar_links_threshold` through the REST API (`PATCH /api/v1/projects/<KEY>/`). It goes from 0 to
0.95 and is 0.30 unless changed; a higher value means fewer, stronger suggestions. It is measured
after the common part is removed, so it is not compared with the score shown on each row. The next
computation uses it. To compute the suggestions at once instead of waiting for the night, an
administrator runs `python -m specivo.cli.similar_links` (or `--project ACME`) in the API container.
After an upgrade that changes how suggestions are chosen, the nightly computation brings every
project up to date, or run that command to do it at once.

### Suggestions across projects

Suggestions stay within one project by default. To allow cross-project suggestions, turn on
**Administration → Settings → Allow link suggestions across projects**, then enable
**Suggest links to other projects** under **Project settings → General** in both projects.
The project settings must allow the same matching method. You need read access to both items,
and project-limited API keys can see a suggestion only when both projects are in scope.
Accepting or dismissing a suggestion requires the matching link permission in each project.
Each computation considers up to eight eligible peer projects in project ID order. Matches
from those projects have a separate quota from matches within the current project.

Turning off either project’s setting hides the cross-project suggestions immediately. The next
sweep removes pending cross-project suggestions. Accepted links and dismissal decisions are preserved.
Instance and project setting changes appear in the security audit log.

## Knowledge health

A project's **Knowledge health** page lists what has gone out of date or is missing in its issues,
wiki and decisions: pages that no longer match the issues they describe, finished work nobody
wrote up, links that lead nowhere. Open it from **Knowledge health** in the project's sidebar, next
to **Glossary**, **Graph** and **Decisions**.

The page needs no AI model: each check is a fixed rule, run again every time you open the page.
You need *View issues* or *View wiki* in the project to open it. It lists only what you may see
yourself: a finding about an issue, a page or a meeting you cannot open, or one whose evidence you
cannot open, is left out of the list and out of the counts.

![The Knowledge health page of a project, on the Stale wiki pages tab](../../assets/img/knowledge-health.webp)

### What it checks

Each check has a tab with its number of findings. A count ending in **+** means the check found
more than 500 and the list stops there. If a check takes too long, its tab says so; reload the page
to run it again.

| Tab | What it lists |
|---|---|
| **Stale wiki pages** | Pages that document or implement an issue (a **Documents** or **Implements** link, either way round) where the issue was resolved, closed or reopened, or its subject or description changed, after the page was last edited. A change within the first day after the edit does not count (the usual order is to write the page, then close the issue). |
| **Resolved issues without documentation** | Issues of the trackers that need documentation (**Feature** unless changed) that were resolved or closed in the last 90 days, and that no wiki page links to or mentions. A page in the trash does not count. |
| **Decisions without an issue** | Accepted decisions that still need an implementing issue, decided (or recorded, when they have no date) more than 14 days ago, with no **Implemented by** link. See [Decision log](decisions.md). |
| **Orphan wiki pages** | Top-level pages (no parent, not the home page) that nothing links to: no link from an issue, a comment or another page, and no decision documented in them. |
| **Broken links** | Issues and pages whose text, or a comment on them, links to something you cannot open: it does not exist, or you may not see it. The two look the same, so the list never tells whether a hidden item exists. Links into a project you cannot read are left out. |
| **Meeting action items without an issue** | Open action items of the project's meetings that no issue tracks, recorded more than 3 days ago. See [Citing meeting passages](../projects/meeting-passages.md#summary-and-outcomes). |

Each finding shows the issue, page, decision or meeting it is about, linked, and why it was
listed, for example *ACME-12 was resolved on Dec 3, 2026, after the page was last edited on Nov 28,
2026*. Dates are in your own time zone.

### Act on a finding

The title of each finding opens it; stale and orphan pages also have **Open page**, broken links
**Open source** and action items **Open meeting**. The other actions depend on the check and need
a permission in the project:

| Check | Actions | Needs |
|---|---|---|
| Stale wiki pages | **Mark as reviewed** | *Manage wiki* |
| Resolved issues without documentation | **Link a page**: pick a wiki page, and **Add link** stores a **Documents** link from it to the issue. **Documentation not needed** | *Edit issues*; linking also needs *Manage wiki* |
| Decisions without an issue | **Link an issue** opens the decision's **Issues and pages**. **No implementation needed** unticks **Needs an implementing issue** on the decision | *Manage decisions* |
| Orphan wiki pages | **Dismiss finding** | *Manage wiki* |
| Broken links | **Dismiss finding** | *Edit issues* for an issue, *Manage wiki* for a page |
| Meeting action items without an issue | **Dismiss finding** | *Manage meetings* |

**Mark as reviewed**, **Documentation not needed** and **Dismiss finding** take an optional reason.
They hide the finding for everyone in the project, but only until what it was about changes: a stale
page comes back when an issue it describes changes again, a resolved issue when it is finished
again later, a broken link when a newer broken link turns up. **Show dismissed findings** lists the
hidden ones of the tab, with the reason.

AI agents read the same report with `specivo_knowledge_report` and dismiss findings with
`specivo_dismiss_finding`. Over the REST API, `GET /api/v1/projects/<KEY>/knowledge-report/` lists
the findings, `POST .../knowledge-report/dismissals/` dismisses one and
`DELETE .../knowledge-report/dismissals/<id>/` shows it again.

### Knowledge health settings

Project managers change the numbers the checks use in **Project settings → Knowledge health**:

- **Days before a page can become stale** (default 1): how long after a page is edited a change of
  its issue still does not make it stale.
- **Trackers that need documentation** (default `Feature`): tracker names, separated by commas.
  Leave the field empty to turn off **Resolved issues without documentation**.
- **Days to look back for resolved issues** (default 90).
- **Days before a decision needs an issue** (default 14).
- **Days before a meeting action item needs an issue** (default 3).

Over the REST API they are the `knowledge_health` object of `PATCH /api/v1/projects/<KEY>/`.

**Show a documentation hint when an issue is resolved**, in **Project settings → General**, is on
unless you untick it. It controls the hint described in
[When no wiki page documents the issue](../issues/updating.md#when-no-wiki-page-documents-the-issue)
(`typed_link_hints` over the REST API).

![The Knowledge health tab of the project settings](../../assets/img/knowledge-health-settings.webp)

### The review banner on wiki pages

When a page is on the **Stale wiki pages** list, people who may manage the wiki see a box above
its text that says why, for example which issue was resolved after the page's last edit. Update the
page if it needs it, then click **Mark as reviewed**: the box goes away and the page leaves the list
until an issue it describes changes again. Readers without *Manage wiki* do not see the box.

![The review banner above a stale wiki page](../../assets/img/wiki-stale-banner.webp)

## What's next

- [Wiki overview](index.md) — pages, slugs, nesting, and protected pages.
- [Creating & editing pages](editing.md) — write, edit, and attach files.
- [Project glossary](glossary.md) — concepts, aliases, and where they are mentioned.
- [Decision log](decisions.md) — decisions, their sources and the issues that implement them.
