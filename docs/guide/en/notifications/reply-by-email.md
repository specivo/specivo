---
description: Answer an issue notification from your mail program and the answer becomes a comment on the issue. What ends up in the comment, what does not, the "via e-mail" mark, the notices you may get back, and why you should not forward notifications.
---

# Replying by e-mail

When your administrator has turned it on, you can answer an issue notification straight from your
mail program. Your answer becomes a comment on the issue, posted as you, as if you had written it on
the web.

## How to tell that you can reply

A notification you can answer ends with the line **Reply to this e-mail to add a comment.** Press
**Reply** in your mail program, write above the quoted text, and send. The comment usually appears
on the issue within a minute.

A notification has no such line, and replying does nothing, when:

- your administrator has not turned on replies, or the project does not take part (a project
  manager chooses this under **Settings → General → Replies by e-mail**);
- you cannot add comments in that project;
- the mail contains a **private note**. Mail with a private note never carries a reply address, so a
  private note can never be quoted back into a public comment.

## Each notification has its own reply address

The reply goes to an address made for you and for that issue, such as
`reply+abcd…@example.com`. That address is what tells Specivo who you are and which issue you are
answering. Your mail program fills it in when you press **Reply**; you never type it.

Two more checks run before the comment is added:

- **You must send from your own address**, the one in your Specivo profile. A reply from another
  mailbox is refused (unless your administrator relaxed this check).
- **Your mail must pass your provider's mail authentication** when your administrator's mail server
  reports it.

Specivo also checks again that you can still see the issue and add comments, at the moment it
processes your reply.

## What ends up in the comment

- **Your text above the quote.** Specivo cuts off the quoted notification, the "On … wrote:" line
  above it and your signature (after a `-- ` line). If you answer between quoted lines, the quoted
  lines stay as Markdown quotes (`>`) so the comment still reads in order.
- **Mentions** in your own text, such as `@sam`, notify people as on the web. Mentions inside quoted
  lines do not notify anyone.
- **Attachments**, up to 20 per reply, each within the upload size limit and of a type the web upload
  accepts (images, PDF, text, CSV, Office documents, archives and the like).

## What does not

- **Inline images** pasted into the body of the mail. Attach the picture as a file instead.
- **Signature files, calendar invitations, forwarded messages** attached as mail, and
  `winmail.dat` files.
- **HTML formatting.** HTML mail is turned into plain text.
- **Mail from an address that is not yours** (see above).

If some attachments were left out but the comment was added, you get a short mail that names the
files that were skipped.

## The "via e-mail" mark

A comment that came by mail shows a small **via e-mail** mark. You, and
administrators, also see an **Original message** link under it while the received mail is still kept
(30 days by default). Everyone else sees only the comment.

![A comment on an issue with the via e-mail mark](../../assets/img/issue-mail-comment.webp)

## When your reply is refused

If Specivo cannot add your reply, it usually sends you a short notice, to your own address, with one
sentence that says why:

| The notice says | What to do |
|---|---|
| Your reply address has expired. | Reply addresses work for 90 days by default. Comment on the web, or answer a newer notification. |
| Your reply was refused because it came from … | Send from the address in your Specivo profile. |
| Your reply did not pass email authentication. | Your mail provider's checks failed. Comment on the web and tell your administrator. |
| Reply by email is turned off. | The project or the whole instance no longer takes replies. Comment on the web. |
| The issue is no longer available to you. | The issue was deleted or you can no longer see it. |
| You no longer have permission to comment on this issue. | Ask a project manager for access. |
| You have reached the limit for replies by email. | Wait an hour, or comment on the web. |
| Your reply did not contain a comment or an accepted attachment. | Write your text above the quote and send again. |
| Your reply could not be added because its content was invalid. | Comment on the web. |
| Your reply was too large to process. | Send smaller attachments, or upload them on the web. |
| Your reply could not be processed, so please comment on the web. | Specivo tried several times and gave up. |

Some refusals are silent on purpose: mail to an address that is not a valid reply address, mail from
a deactivated account, and automatic mail (out-of-office replies, bounces) never get an answer. At
most three notices an hour and ten a day reach you; your administrator can change those limits.

## Do not forward notifications

The reply address in a notification lets whoever has it post a comment as you on that issue, until
it expires. Keep it to yourself:

- **Do not forward notifications** to other people or to mailing lists. Ask them to watch the issue
  instead.
- **Do not set up automatic forwarding** of notifications to another mailbox. A reply from the other
  mailbox is refused anyway, because it does not come from your address.
- Be careful with **Reply all** when the notification was copied to someone else.

If you think someone else has a notification of yours, ask an administrator to **revoke your reply
addresses**. Every reply address in the mail you received so far stops working at once, and new
notifications carry new ones. Changing your e-mail address, resetting your password or signing out
everywhere does the same.

## What's next

- [Notifications](index.md): what you are notified about, and when it is mailed.
- [Notification settings](settings.md): choose what reaches your mailbox.
- [Incoming mail](../install/incoming-mail/index.md): for administrators, how to set replies up.
