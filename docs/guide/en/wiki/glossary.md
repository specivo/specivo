---
description: The project glossary in Specivo — concepts with their aliases, found in issues and wiki pages by whole-word matching with no AI model, and how to promote and merge concepts the AI found.
---

# Project glossary

Every project has a **Glossary**: the words the project uses, each with the other names people write
for it. "Single sign-on" might also appear as "SSO" or "OIDC login". Specivo finds these names in the
project's issues and wiki pages and lists, on each concept's page, where it is mentioned. AI agents
see the same links through the [link graph](history-linking.md#the-project-link-graph).

Matching compares whole words. It needs no AI model, so it works on an install with no AI provider,
and no text leaves your server.

Open it from **Glossary** in the project's sidebar, under **Wiki**.

## Who can do what

| You can | With |
|---|---|
| See the list and the concept pages | *View issues* or *View wiki* in the project |
| Create, edit, archive and restore concepts, add and remove aliases, promote and merge | *Manage the glossary* (it needs *View wiki*) |
| Reject a mention in an issue | *Edit issues* (and *Manage the glossary*, for a mention the glossary found) |
| Reject a mention in a wiki page | *Manage wiki* (and *Manage the glossary*, for a mention the glossary found) |

Someone who may only read sees the same pages without any button that changes them. A project you
are not a member of answers "not found".

A concept's mentions follow what you may see: an issue you may not open, such as a private issue,
is left out of the list and of the counts, and so is a page of a wiki you may not read.

## The list

Concepts are listed by name, under their first letter. Each row shows the concept's kind (term,
feature, external system or decision), its first aliases and how many mentions you can see.

- **Search** finds a concept by its name or any of its aliases.
- **Kind** shows one kind only.
- **Show archived** lists the archived concepts instead of the others.
- **Show extracted** appears only when the project uses
  [concept extraction](../projects/index.md#concept-extraction-ai). It adds the concepts the AI model
  found, marked **Extracted**, so you can promote or merge them (see below).

The list updates as you type; the address keeps the filters, so you can share or bookmark it.

## Create a concept

Click **New concept** and fill in:

- **Name**: the name people should use. It is matched like an alias.
- **Match case**: for a short acronym such as "CI", so that "ci" in a lower-case word list is not
  counted.
- **Kind**: term, feature, external system or decision.
- **Description** (optional): a sentence or two on what it means in this project. It is shown as
  plain text, with its line breaks.

While you type the name, the form counts the issues and wiki pages you can see that would
match it. The preview updates when you change **Match case**. **Create concept** opens the
new concept, where you add its aliases.

## Aliases

The **Names it is found by** section lists the concept's name (marked *name*) and its aliases. To
add one, type it in **Add an alias**. While you type, Specivo counts how many issues and wiki pages
you can see it would match, before anything is saved, so you can tell a useful alias from one that
is too broad. Press **Enter** or click **Add alias** to save it; the field is ready for the next one.

Tick **Match case** before adding an alias that must match exactly as written. An alias with
**Match case** shows **Aa** on its chip. To change an alias, remove it with the **×** on its chip and
add it again.

Limits:

- A name or alias has 2 to 200 characters, with at least one letter or digit.
- A concept has at most 50 names and aliases; a project at most 2,000 across its active concepts.
- A name or alias belongs to one concept of the project. Adding one that another concept already
  holds is refused and names that concept.

Mentions of a new alias appear on the concept page once matching has run, usually within a minute.

## How matching works

Specivo reads an issue's subject and description, a wiki page's title and text, and the passages of
[meeting transcripts](../projects/meetings.md). Comments are not read. Redacted words of a transcript
are never matched.

- **Whole words only.** The characters on each side of a match must not be a letter, a digit or an
  underscore: "SSO" is found in "SSO," "(SSO)" and "SSO's", but not in "crossover" or
  "sso_enabled". Thai, Lao, Khmer, Myanmar, Chinese and Japanese are written without spaces, so a
  side of a name in one of these scripts needs no such boundary.
- **Case and width are ignored** unless the alias has **Match case**: "sso", "SSO" and full-width
  "ＳＳＯ" all match.
- **A space matches any white space** within a paragraph, but not across a blank line.
- **Code and links are skipped**: code spans, code blocks, URLs and link targets never count as a
  mention.
- **The longest name wins** where two overlap: "single sign-on" is found rather than "sign-on".
- **One row per item.** An issue or page that mentions the concept several times is listed once,
  with the first match as its excerpt and the number of matches.

Everything is matched again after any change to the glossary, and an issue or page is matched again
when its text changes.

Glossary concepts are part of the link graph and of the context pack AI agents read for an issue or
page (`specivo_context_pack`) whether concept extraction is on or off. Concepts the AI model found
appear there only while the extraction is on.

## Where it is mentioned

The concept page groups its mentions under **Issues**, **Wiki pages** and **Meetings** (passages of
meeting transcripts), with the number in each.
Every row links to the issue or page, shows the excerpt around the match and says where the mention
came from: the glossary (a rule), or the AI model with its state (see
[Where a link came from](history-linking.md#where-a-link-came-from)). The counts in the list and on
the page are the rows you can see. Mentions in a meeting count only for people who may open that
meeting. An extracted concept found only in restricted meetings is hidden from everyone else.

**Reject** removes a wrong mention, for example an alias used in another sense in one issue. It
leaves the concept for good: matching and concept extraction do not bring it back. Mentions the AI
model found with a confidence below the project's threshold are suggestions, and are not listed here.

## Promote and merge extracted concepts

When the project uses [concept extraction](../projects/index.md#concept-extraction-ai), the concepts
the AI model finds can be listed beside yours (**Show extracted**). An extracted concept is
kept only while the extraction is on and the model keeps finding it. Its page offers two actions to
people who may manage the glossary:

- **Promote** makes it a glossary concept: it stays when the extraction is switched off or stops
  finding it, and you can then edit it and add aliases.
- **Merge into a glossary concept**: when it is another name for a concept you already have, search
  for that concept in **Merge into** and confirm. Its name and aliases become aliases of the
  concept you chose, its mentions move there, and it leaves the glossary. Its description is kept:
  it becomes the description of the concept you chose if that one had none, or is added below
  its own after a separator line. Its kind is kept too when the concept you chose still has the
  default kind, term. A merge cannot be undone.

Both update the page without reloading it; after a merge it shows the concept that remains.

## Archive a concept

**Archive** takes a concept out of the list and out of the link graph, and it is no longer matched.
Its names stay reserved, so no other concept can take them. Only a glossary concept can be archived:
promote an extracted one first. Find it under **Show archived** and click
**Restore** to bring it back; it is matched again.

## What's next

- [History & linking](history-linking.md) — the link graph, and where each link came from.
- [Concept extraction](../projects/index.md#concept-extraction-ai) — let an AI model find concepts.
- [AI agents: concepts](../ai-agents/capabilities.md#concepts) — what agents can read and do with the
  glossary.
