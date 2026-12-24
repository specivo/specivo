---
description: All nine issue relation types in Specivo — relates, duplicates, blocks, precedes, and copied — what each means, when to use it, and how to add or remove a relation.
---

# Relations between issues

A **relation** is a typed link between two issues. Relations capture how work fits together: what
blocks what, which issue duplicates another, what order things should happen in. They're informational
links and dependency markers — they don't move issues through statuses on their own.

![Relations on an issue](../../assets/img/issue-relations.webp)

## The relation types

Specivo has five canonical relations. Four of them are *directional*, so each one also has a reverse
that shows up on the other issue automatically — nine named links in all.

| Relation | Reverse | What it means | When to use it |
|---|---|---|---|
| **relates to** | relates to | A plain, symmetric link between two issues | They're connected and worth reading together, with no dependency |
| **duplicates** | **duplicated by** | This issue describes the same thing as another | You found a second report of the same bug or request |
| **blocks** | **blocked by** | A blocked issue can't proceed until its blocker is done | One piece of work must finish before another can start |
| **precedes** | **follows** | A scheduling order: one should happen before the other | You want a sequence; **precedes** can carry an optional delay in days |
| **copied to** | **copied from** | Records that one issue was copied or derived from another | You split or cloned an issue and want to keep the trail |

**relates** is symmetric — it reads the same from either side. The other four are directional: if
`ACME-10` **blocks** `ACME-11`, then `ACME-11` shows **blocked by** `ACME-10`.

!!! note "Precedes can carry a delay"
    When you add a **precedes** relation you can set an optional **delay in days** — useful when the
    follow-up work shouldn't start immediately after the first issue finishes.

!!! warning "No circular dependencies"
    Specivo prevents circular **blocks** and **precedes** chains. If `A` blocks `B` and `B` blocks `C`,
    you can't then make `C` block `A` — the loop would be impossible to satisfy, so Specivo refuses it.

## Rescheduling along precedes

When you change an issue's start or due date and other issues **follow** it, Specivo shows the plan
before it saves anything. The **Check the new dates** dialog lists every issue that would move, with
its old and new start and due dates and why it moves (**Your change**, **Follows ACME-10, 2 days
gap**, **Moves with its parent**). Each follower keeps its duration and its delay.

- **Apply to N issues** saves your change and moves every follower, all at once.
- **Change only this issue** saves your dates and leaves the followers where they are.
- **Cancel** changes nothing and puts the field back.

A change that moves no other issue saves straight away, without the dialog.

Once the dates are saved the page reloads and says what changed at the top, for example **Dates
saved: 3 issues moved.** Screen readers read the same message out. Close it with the **×** button;
it is shown only once.

The cascade is all or nothing. If it would have to move an issue you can't edit, the dialog lists that
issue under **Blocked** with the reason, and **Apply** stays disabled.

Issues you can't see are never named or counted, and the dialog shows nothing that depends on their
dates:

- An issue you can see whose dates depend on issues you can't see is listed under **May move**,
  without dates.
- When issues you can't see follow your change, the dialog says so: "Issues you cannot see follow
  this change. If one of them would have to move, nothing will be changed."
- If one of them would really have to move, **Apply** is refused ("Some of these issues cannot be
  moved, so nothing was changed.") and stays off until you open the dialog again. **Change only
  this issue** and **Cancel** still work.

If someone changes one of the dates while the dialog is open, hidden issues included, applying
shows **Dates changed meanwhile** and a fresh preview.

### When an issue starts too early

An issue that starts before one of its predecessors ends shows a notice in the dates card of its
sidebar, for example **Starts before ACME-12 ends, 2 days short**. **Fix dates** opens the same dialog
with the smallest move that ends the conflict: the issue starts on the first allowed day and keeps
its duration, and its own followers move with it if they have to.

## Add a relation

1. Open the issue and find the **Relations** section.
2. Choose the relation type (relates, duplicates, blocks, precedes, copied to).
3. Enter the other issue (for example `ACME-11`).
4. For **precedes**, optionally set a delay in days.
5. Save. The reverse relation appears on the other issue automatically.

## Remove a relation

In the **Relations** section, find the link you want to drop and remove it. The matching reverse link
disappears from the other issue at the same time.

## Mentioned in

Below the relations, the **Relations** tab lists where the issue is **mentioned**: the wiki pages,
issues and comments whose text links to it, grouped by kind. A mention is any of:

- the issue's key, such as `ACME-42`, written in the text (not inside code);
- a Markdown link to the issue's address, such as `[the bug](/issue/ACME-42/)`.

Each row shows the page or issue, its project and, when the link has its own text, that text. A
comment row opens the issue at that comment. The list is loaded when you open the tab, and it only
shows what you can open yourself: mentions in a private issue, a private note or a wiki you can't read
are left out. Unlike relations, mentions come from the text, so to remove one, edit the text that
contains it.

Each row also says where the link came from (**written in the text**, **added by alex**, ...), and
the section lists the **Concepts** the issue mentions, which you can **Confirm** or **Reject**. See
[Where a link came from](../wiki/history-linking.md#where-a-link-came-from).

To see the links of an issue as a picture, open its **Graph** tab. See
[Seeing the graph](../wiki/history-linking.md#seeing-the-graph).

## Possibly related

Under **Mentioned in**, the tab lists issues and wiki pages of the project whose content is close to
this issue but that nothing links yet, issues and wiki pages in separate groups (at most ten of
each), each with the start of its text and a score from 0 to 1. The list includes matches by wording or meaning. If you may link the items, **Accept** turns one into a relation (with
another issue) or a typed link such as **Documents** (with a wiki page), and **Dismiss** hides it for
good. See [Possibly related: suggested links](../wiki/history-linking.md#possibly-related-suggested-links).

### How suggestions are matched

**Similar wording** uses shared keywords and titles. **Similar meaning** uses embeddings. Both appear only when
you can read both items. MCP issue and wiki summaries show the matching method. The link graph includes the
method and score in its detailed response.
