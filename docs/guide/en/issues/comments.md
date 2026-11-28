---
description: Commenting on issues in Specivo — Markdown, @mentions to notify teammates, threaded replies, and emoji reactions. Comments are permanent history.
---

# Comments & reactions

Comments are how the conversation around an issue happens. Each comment is a permanent journal entry on
the issue, so the discussion stays with the work it's about.

![Comments on an issue](../../assets/img/issue-comments.webp)

## Write a comment

Scroll to the comment box on an issue, write your update, and post it. Comments are
[Markdown](../reference/markdown.md), so you can use lists, tables, links, and fenced code blocks with
syntax highlighting.

## Attach files to a comment

Click the **paperclip** at the bottom of the comment box, drag files onto the box, or paste an image
from the clipboard. Each file shows as a tile under the box before you post, and you can remove it with
the **×** on its tile. A comment may hold only files, with no text.

![A comment with image thumbnails and a PDF](../../assets/img/issue-comment-files.webp)

- Up to **20 files** can go on one comment. The usual [size limit](attachments.md#size-and-type)
  applies, and Specivo checks it before it uploads.
- **Images** (PNG, JPEG, GIF and WebP) show as thumbnails under the comment. Click one to see it full
  size. Other files show as tiles with their type; click to download.
- The files of a comment also appear on the issue's **Attachments** tab, marked **On comment #N**.
- The e-mail about a new comment lists the names of its files, and the issue's
  [history](updating.md#everything-is-recorded) records files that are added or removed.
- Only administrators can attach files to a **private note**. Replies have no paperclip.

## Edit a comment

Click **Edit** under a comment to change its text, add files or remove files. A comment you edited shows
**edited** with the time. You can edit your own comments with the **Edit own comments** permission, and
anyone's with **Edit any comment**. Administrators can always edit.

## Mention teammates

Type `@username` to mention someone. Mentioning a person **notifies** them, which is the easiest way to
pull a teammate into the discussion or hand something off without reassigning the whole issue.
Only people who can open the issue are notified: mentioning someone who cannot see it (a private
issue, or a project they are not a member of) sends them nothing.

The person gets a [notification](../notifications/index.md) in the app and, if the instance sends
email, a mail that says you mentioned them, in their own language and with a link to your comment. If
they also watch the issue or are assigned to it, they get that one notification about the comment, not
two. When you **reply** to a comment, its author is notified too.

## Reply in threads

Reply to a specific comment to keep a side discussion together as a **thread**, instead of one long
flat list. This keeps related back-and-forth readable even on busy issues.

## React with emoji

Add an **emoji reaction** to a comment — a quick thumbs-up or eyes — when you want to acknowledge
something without adding another comment to the thread.

!!! note "Comments are permanent"
    Comments are part of the issue's permanent history. They're meant as a record of the discussion, so
    treat them as you would a logbook entry. Changes to the issue's fields are recorded separately in
    its [history](updating.md).
