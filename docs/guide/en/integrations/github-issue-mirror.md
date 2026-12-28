---
description: "Create a Specivo issue for every new issue in a GitHub repository and keep it up to date, comments included: the webhook, the Mirror issues panel, rules for labels and other fields, later changes, who is told, private issues, limits, and what the outsider's text can and cannot do."
---

# Mirror issues from GitHub

When someone opens an issue in a connected GitHub repository, Specivo can create an issue in your
project and tell the people you choose. The usual case is a public repository next to a private
Specivo instance: anyone can report a problem on GitHub, and the team works on it in Specivo.

Mirroring is part of a [repository integration](repositories.md): it uses the same connection,
webhook URL, secret and delivery log. It works in one direction only, from GitHub to Specivo.

In this version:

- New issues are mirrored, and **later changes are followed**: edits of the title and description,
  closing, reopening, transfers and deletion. See [Later changes on GitHub](#later-changes-on-github).
- **New comments are copied** to the Specivo issue. See [Comments](#comments).
- **Rules** can set the tracker, priority, tags, assignee, version and status from the labels and
  other fields on GitHub. See [Rules and filters](#rules-and-filters).
- **Nothing is sent to GitHub.** Specivo needs no write access to the repository.
- Issues that were already open when you turned mirroring on are brought in by a script you run
  yourself. See [Issues that are already open](#issues-that-are-already-open).
- Only GitHub repositories can mirror issues. The **Mirror issues** button is shown on GitHub rows
  only.

## What a mirrored issue gets

| From GitHub | In Specivo |
|---|---|
| Title | The subject, cut at 256 characters. A title with no visible text becomes *GitHub issue #N*. |
| Description | The description, as Markdown. Very long text is cut. |
| Issue number and link | The **On GitHub** row in the issue's sidebar, linking to the GitHub issue. |
| Who opened it | **Reported by** in the same row, with a link to their GitHub profile. |

Labels, the type, the milestone, assignees and the priority on GitHub only count where you set up
[rules](#rules-and-filters) for them. Otherwise the Specivo issue gets the tracker, assignee and
privacy you set in the panel below.

The author of a mirrored issue is the **Git** service account (`$git`), not a person: a GitHub
login says nothing about who someone is in Specivo. The issue page shows the GitHub reporter as
text instead.

![The On GitHub row in an issue's sidebar](../../assets/img/github-issue-mirror-sidebar.webp)

## Later changes on GitHub

| On GitHub | In Specivo |
|---|---|
| Title or description edited | The subject or description changes too, unless someone changed it in Specivo. |
| Closed or reopened | A comment by **Git** says so, for a closed issue with GitHub's reason. The status in Specivo changes only by a [rule](#rules-and-filters), and then there is no comment. |
| Labels, type, milestone, assignees or priority changed | What your [rules](#rules-and-filters) set from them changes too, unless someone changed it in Specivo. |
| Transferred to another repository | A comment by **Git**. If that repository is connected to the same project, the **On GitHub** row now links to the issue there and Specivo follows it; otherwise the row says that later changes are not followed. |
| Deleted | A comment by **Git**, and a note in the **On GitHub** row. The Specivo issue stays, and changes that arrive after the deletion are not taken over. |
| Repository renamed or moved to another owner | With the next delivery the links of its mirrored issues get the new name and address. The old `owner/repo#8` still finds the issue. The repository integration keeps its name until you save the new one. |

**Your edits win.** Once someone changes the subject, the description or a field that a rule sets in
Specivo, GitHub's version no longer replaces that field; the others are still followed. The field is
followed again when it holds GitHub's value. The **On GitHub** row names such fields after
*Different on GitHub*. The REST API lists them in `mirror.differs`, and the MCP tool that shows an
issue names them too.

A change to an issue Specivo does not know yet creates it, if the issue was opened after mirroring
was turned on. Changes to older issues are ignored. The deletion of an issue Specivo does not have
is ignored too: no issue is created, not even when an older delivery of the same repository arrives
after it. Such a deletion never stops another connected repository's issue. Deliveries may arrive
late or twice; an older one never undoes a newer one. GitHub's times have whole seconds: when
something is changed and changed back within one second, the delivery that arrives last counts.

An issue deleted in Specivo stays deleted, whatever happens on GitHub. An issue moved to another
Specivo project is no longer changed: mirroring was turned on for its old project only.

When both repositories are connected, a transfer moves the link only once the **old** repository's
webhook has reported it. The new issue waits for that report up to an hour, then gets a Specivo
issue of its own. It gets one at once when the old repository is no longer connected or does not
mirror issues. After the transfer the old repository can no longer change the issue. It can only
delete comments that were copied from it.

Specivo trusts the repository name you entered, not a name or an id from a delivery. After a rename
on GitHub deliveries are still accepted and the mirrored issues link to the new address, but the
integration keeps the name you entered until you save the new name and URL in its settings. Until
then it takes over no other issues: not those left by a connection you removed, nor those
transferred to it. Issues of a repository that was renamed while it was **disconnected** stay in
Specivo, but are not followed again.

Once GitHub has reported the new name, the repository's row on the **Repositories** tab shows it. Click
**Use the new name** to confirm it. Saving **any other** name in the edit dialog, or the new one
before GitHub has reported it, connects a different repository, and the dialog warns you: the issues
of the old one stay, and are followed again only when you connect the old one again. In the REST API,
send the integration's `reported_repo_name` back as `confirm_reported_name` in an update; it answers 409
`repository_name_changed` if GitHub has reported another name since.

!!! note "Private repositories and public projects"
    When the repository has become private and the issue in Specivo is public, new text from GitHub
    is kept out of it. An issue transferred into a private repository does not take a public issue
    along, and a private repository's new name after a rename is not shown on public issues. In a
    transfer the public issue stays without naming the new place, and, if the private repository is
    connected as well, a new private issue is created. On such a public issue *Different on GitHub*
    can only name the status: what changed in a private repository is not for everybody. The same
    holds after the repository was disconnected.

## Rules and filters

Rules say what a value on GitHub means in your project. They belong to one repository and are part
of the **Mirror issues** panel.

![The rules of a repository in the Mirror issues panel](../../assets/img/github-issue-mirror-rules.webp)

Click **Add rule**, choose what the rule does, enter the value on GitHub and choose the value here:

| Rule | On GitHub | Sets |
|---|---|---|
| **Label sets the tracker** | The name of a label | A tracker |
| **Label sets the priority** | The name of a label | A priority |
| **Label adds a tag** | The name of a label | A tag of the project |
| **Type sets the tracker** | The name of an issue type | A tracker |
| **State sets the status** | Closed as completed, as not planned or as duplicate, or reopened | A status |
| **Assignee sets the assignee** | A GitHub login | A person |
| **Priority sets the priority** | A value of the issue field **Priority** | A priority |

The arrows move a rule up or down, and the cross removes it. The line below the rules shows what an
issue gets without a matching rule. Click **Save** when you are done.

- **The first matching rule wins** for each field. A type wins over a label for the tracker, and the
  Priority field over a label for the priority. Every tag whose rule matches is added. Upper and
  lower case do not matter. A repository can have up to **100 rules**.
- **Without a match the default is used**: the tracker and the assignee of the panel, and the
  instance's default priority.
- With **Set the version from the milestone** ticked, an issue gets the project's open version that has the name of its
  milestone. Specivo never creates a version, a tag or a person.
- **Rules decide only what they name.** A label or a login on GitHub can pick one of the values you
  listed and nothing else. No rule makes an issue public or private.
- **The assignee of a private issue can see it.** For issues the mirror creates private, that is the
  person your rule or the panel names. When someone made the issue private in Specivo later, GitHub
  no longer changes its assignee.
- **Saving rules changes no existing issue.** They count for new issues, and for an issue that is
  already mirrored from the next time that field changes on GitHub.
- The filters under **Which issues to mirror** decide which GitHub issues get a Specivo issue: only
  those with one of the labels you ask for, never those with a label you exclude, and none opened by
  bots if you skip them. A label added later brings an issue in, if the issue was opened after mirroring was turned on. An
  issue that is mirrored already is followed whatever its labels are.

When you save, Specivo checks that everything a rule names exists and can be used. If a tracker,
tag, priority, status or person is deleted later, the default is used instead and the delivery log
names the rule. Such a rule does not stop you from saving other settings.

!!! note "Workflow rules"
    The status, and the tracker of an issue that exists already, change as **Git**, with the **Issue
    mirror** role. That role has no workflow transitions until an administrator grants them in
    **Administration → Workflows**. If the instance has workflow rules and the role may not make the
    change, the issue keeps its value and the delivery log says so. For a closed or reopened issue
    Git then adds the comment instead. An instance with no workflow rules allows every change.
    The panel names the status changes that the role has no transition for, and for which tracker. Fields
    that the workflow requires are not part of that; **Try with an issue** checks them for one issue.

### Try the rules

Under **Try with an issue**, enter the number of a GitHub issue that is already mirrored here, and
click **Try the rules**. Specivo shows what a new issue like it would get and which rule decided. It
goes by the rules as they are in the panel, saved or not, and changes nothing.

![The result of trying the rules with an issue](../../assets/img/github-issue-mirror-try.webp)

- **Not known yet** means that GitHub has not told Specivo about that part of the issue. Specivo goes
  by the last delivery and does not ask GitHub. Issues mirrored before version 0.23.0 are not fully
  known until they change on GitHub.
- *The workflow does not let Git set this on the issue now* means that the mirrored issue itself would
  keep its value. A new issue gets its tracker in any case.

### When someone else changed the settings

If someone saves other settings while your panel is open, your **Save** is refused, and what you
entered stays in the panel. **Load the saved settings** drops your changes and shows the saved ones.
**Replace them with mine** saves yours in their place.

### Rules in the REST API

The rules are in `settings.issue_mirror` of the [repository integration](repositories.md):

```json
{
  "rules": [
    {"source": "label", "value": "bug", "target": "tracker", "target_id": 2},
    {"source": "label", "value": "bug", "target": "tag", "target_id": 7},
    {"source": "state", "value": "completed", "target": "status", "target_id": 5}
  ],
  "milestones": true,
  "filters": {"with_labels": [], "without_labels": ["spam"], "skip_bots": true}
}
```

`source` is `label`, `type`, `state` (`completed`, `not_planned`, `duplicate`, `reopened`),
`assignee` or `priority`. An update replaces the whole `issue_mirror` block, so send the other
settings with it. Send back the `settings_version` you read as well: the update is then refused with
409 `repository_settings_changed` if someone changed the settings, the address or the scope in between.

`POST /api/v1/projects/{key}/repositories/{id}/issue-mirror/try/` with the `number` of a mirrored
issue, and optionally `issue_mirror`, tries the rules. `unsure` names the fields whose value is only a
guess, because GitHub has not sent what they depend on (`unknown`).

For a private repository and a public issue in Specivo, only the status follows GitHub. The other
fields and tags stay as they are, like the text.

## Comments

A new comment on a mirrored issue becomes a comment by **Git** in Specivo. Its first line says who
wrote it and links to the comment on GitHub, and a **GitHub** badge marks it.

![A comment copied from GitHub in an issue's activity](../../assets/img/github-issue-mirror-comment.webp)

**It works one way.** A comment you write in Specivo stays there: nobody on GitHub sees it. A note
above the comment box of a mirrored issue says so. To answer the reporter, write on GitHub.

| On GitHub | In Specivo |
|---|---|
| Comment written | A new comment by **Git**. |
| Comment edited | The text changes too, and the comment shows as edited, unless someone changed it in Specivo. It is followed again once it holds GitHub's text. |
| Comment deleted | The text is removed, also when someone changed it in Specivo. A line says that the comment was deleted on GitHub; it names nobody. |

- Comments on **pull requests**, review comments and reactions are not copied.
- Comments written before the issue was mirrored are not imported. To bring one in, redeliver its
  `created` delivery from GitHub once the issue is in Specivo. This works for deliveries GitHub
  still lists and that Specivo did not refuse before comments were supported. If the comment was
  edited or deleted since, redeliver those deliveries too.
- Comments by bots are copied like any other.
- Search leaves copied comments out by default, like other comments by service accounts
  (`SEARCH_EXCLUDE_BOT_COMMENTS`, see [Semantic search](../install/semantic-search.md)).
- A comment that arrives before its issue waits for it. If the issue is not mirrored, the comment is
  ignored; a comment never creates an issue.
- When the repository is private and the issue in Specivo is public, new text stays out. A
  deletion still removes the text.
- An issue moved to another Specivo project gets no comments any more, and a comment deleted on
  GitHub keeps its text there. Edit that comment by hand if the text has to go.
- After GitHub transferred the issue to another repository, an older comment may have another id
  there. Specivo then recognizes it by its author and the time it was written. When two comments
  could be meant it leaves both as they are, and the delivery log says so for a deletion.
- Deletions reach Specivo only while mirroring is on and the webhook sends **Issue comments**. One that
  arrived before you turned mirroring off, or disabled the integration, still removes the text.

**Who is told.** The assignee and the watchers get a notification for a new comment, as for any
comment by an automation. Edits and deletions of a comment tell nobody.

To stop copying comments, clear **Copy new comments from GitHub** in the panel. Edits and deletions
of comments copied before are still followed.

## Set it up

You need the **Manage project settings** permission. If the repository is not connected yet,
[connect it](repositories.md#connect-a-repository) first.

### In Specivo

1. Open the project's **Settings → Repositories**.
2. On the GitHub repository's row, click **Mirror issues**.
3. Tick **Create an issue here for each new issue on GitHub**. The first time, this also puts you
   on the list of **People to tell**.
4. Choose a **Tracker**, and fill in the other fields (see [The panel](#the-panel)).
5. Click **Save**.

![The Mirror issues panel on the Repositories tab](../../assets/img/github-issue-mirror-panel.webp)

### On GitHub

The repository's webhook must send **Issues** and **Issue comments** events as well:

1. In the repository on GitHub, open **Settings → Webhooks** and edit the webhook that points to
   Specivo.
2. Under **Which events would you like to trigger this webhook?**, choose **Let me select
   individual events** and tick **Issues** and **Issue comments** (or choose **Send me everything**).
3. Save the webhook.

GitHub must be able to reach your Specivo instance at the webhook URL. Specivo's own sign-in does
not get in the way, but a firewall, or a proxy login in front of the hook URL, does. The `ping`
GitHub sends when a webhook is created shows in the delivery log as *Processed: Ping received* when
it got through. See [Set up the webhook on the forge](repositories.md#set-up-the-webhook-on-the-forge).

Until mirroring is turned on, issue events are answered and listed in the delivery log as
*Ignored: Issue mirroring is off for this repository; nothing was stored.* To bring in an issue
that was opened while mirroring was off, turn mirroring on, then redeliver that issue's `opened`
delivery from GitHub.

## Issues that are already open

GitHub reports only what happens from now on. The script `replay_github_issues.py` lists the open
issues of a repository on GitHub and sends each to Specivo as if it had just been opened. Use it
once to bring in the issues that are open already, or regularly to catch up on webhooks that never
arrived. Specivo itself still never contacts GitHub.

!!! note "A temporary tool"
    The script fills a gap until Specivo can import and poll GitHub issues by itself. It is removed
    then.

### Prepare the script

1. In the **Mirror issues** panel, under **Issues that are already open**, click **Make a replay
   key**. Copy the webhook URL and the key: the key is shown only once.
2. Copy
   [`scripts/replay_github_issues.py`](https://github.com/specivo/specivo/blob/main/scripts/replay_github_issues.py)
   to any machine that reaches both `api.github.com` and your Specivo instance. It needs Python 3.10
   or later and nothing else.
3. Put the address and the key in the environment. For a private repository, or one with thousands
   of issues, also set a GitHub token that may read its issues; the script sends it to GitHub only.

    ```bash
    export SPECIVO_HOOK_URL='https://specivo.example.com/hooks/github/<id>/'
    read -rs SPECIVO_REPLAY_KEY && export SPECIVO_REPLAY_KEY
    ```

4. See what it would send, then run it:

    ```bash
    python3 replay_github_issues.py acme/widgets --dry-run
    python3 replay_github_issues.py acme/widgets
    ```

The replay key can create mirrored issues in this repository's project and nothing else: no pushes,
pull requests, edits or comments. Do not give the script the webhook secret, which can. Keep the key
secret all the same: whoever has it can invent issues, and so use up the hourly limit or take the
place of a real one. **Remove the replay key** in the panel when you no longer need it.

![The replay key in the Mirror issues panel, just made](../../assets/img/github-issue-mirror-replay-key.webp)

Running the script again is safe. An issue Specivo already has is not created twice, and a run that
stopped halfway is completed by the next one. Each run stops after **50 new issues**, because
Specivo creates 60 an hour for one repository (see [Limits](#limits)); run it again an hour later
for the next ones. For a large import, the administrator can raise `ISSUE_MIRROR_ISSUES_PER_HOUR`
for a while, and you pass a higher `--max-new`. New issues that GitHub reports meanwhile count toward
the same limit, so they may wait for the next hour.

### Import without telling anybody

1. In the panel, turn mirroring on with an empty **People to tell** list, no one in **Assign new
   issues to**, and no rule that sets an assignee. On GitHub, leave **Issues** unticked in the webhook.
2. If the project has [outgoing webhooks](webhooks.md) that should stay quiet, disable them. Pages
   that are open in a browser still update live.
3. Run the script until it says *Nothing new*. If it sends the same issues every time, they failed: the
   [delivery log](#in-the-delivery-log) says why. Then wait until **Waiting to be processed** is gone
   from the panel.
4. Fill in **People to tell** and **Assign new issues to**, save, and enable the outgoing webhooks.
   On GitHub, tick **Issues** and **Issue comments**.
5. Run the script once more, for issues opened in the meantime.

Nobody watches the imported issues, so later comments on them notify nobody until someone does.

### Catch up regularly

If GitHub cannot reach your instance, or not always, run the script from cron with
`--created-since`. This looks every hour at the issues opened in the last two days:

```cron
15 * * * * . $HOME/.config/specivo-replay.env && python3 $HOME/replay_github_issues.py acme/widgets --created-since 2d
```

Keep the `export` lines in that file, and make it readable by you only (`chmod 600`).

### What the script does not do

- It sends **open issues only**. A closed one would arrive as new work.
- The Specivo issue is dated on the day of the import. The reporter and the link to GitHub are kept.
- Comments written before the import are not copied.
- It only creates. Edits, closing and comments that Specivo missed on an issue it already mirrors are
  not caught up.
- An issue that is closed on GitHub while the script runs can arrive as open.
- Your rules and filters apply, and outgoing webhooks and live updates fire, as for any new issue.

### When the script stops

| It says | What to do |
|---|---|
| Specivo ignored the issue | The [delivery log](#in-the-delivery-log) says why. If mirroring is off, turn it on and run the script again. If the log names another repository, correct the webhook URL or the repository's name in Specivo, then use a new label, for example `--label 2`. |
| Specivo takes no more for now (429) | Sixty new issues of this repository wait already. Run the script again in an hour. |
| Specivo refused the signature (401) | The key is wrong, was replaced or was removed. Make a new one. |
| Specivo does not know this webhook URL (404) | Check the URL, and that the integration is not disabled. |
| The repository is now called *owner/new* | Save the new name in the repository's settings in Specivo, then use it with the script. |
| *Nothing new*, but issues are missing | [Filters](#rules-and-filters) may have left them out. After changing the filters, run the script with a new label: Specivo does not look at the same delivery twice. |
| GitHub's request limit is reached | Wait until the time it names, or set `GITHUB_TOKEN`. |

## The panel

| Field | What it does |
|---|---|
| **Create an issue here for each new issue on GitHub** | Turns mirroring on or off for this repository. Turning it off keeps the other settings. |
| **Tracker** | Required. The tracker of the new issues. It needs a default status, and a tracker that has required fields in this project is refused, because a mirrored issue cannot fill them in. |
| **Assign new issues to** | Optional. The person who gets each new issue. Git must be allowed to assign issues to them. |
| **People to tell** | Up to **20 people**. Each gets a notification (and an e-mail, by their notification settings), and watches the new issue. The hint under the field counts them, for example *2 of 20 people*. |
| **Create as private issues** | Off by default. See [Private issues](#private-issues). |
| **Copy new comments from GitHub** | On by default. See [Comments](#comments). |
| **Rules**, **Which issues to mirror** | See [Rules and filters](#rules-and-filters). |
| **Try with an issue** | See [Try the rules](#try-the-rules). |
| **Issues that are already open** | Makes or removes the replay key. See [Issues that are already open](#issues-that-are-already-open). |

While the box is ticked, the panel also repeats the two steps on GitHub. Below them it shows how
mirroring is doing:

| Line | Meaning |
|---|---|
| **Last issue** | The latest mirrored issue **you may see**, and when it was created. Someone who may not see private issues sees the latest one they can open, not a newer private one. *None yet* when there is none. |
| **Last failure** | Shown after a failure: when the last delivery failed, and whether it will be tried again. When the tracker gained required fields, it says *The tracker has required fields that a mirrored issue cannot fill in.*; for other failures, the delivery log has the cause. |
| **Waiting to be processed** | Shown when issues or comments wait: for the hourly limit (see [Limits](#limits)), for another attempt, or in the queue. |
| **Dropped in the last 30 days, because too many were waiting** | Shown when issues or comments were not mirrored because the queue was full. |

**Delivery log** opens the repository's [delivery log](#in-the-delivery-log); **Close** closes the
panel without saving.

The project's issue tracking must be on; otherwise the save asks you to turn it on first.

### People you cannot choose

When you save, Specivo checks every person in **Assign new issues to** and **People to tell**. A
person who is refused gets a mark on their chip and a message under the field:

| Message | Why | What to do |
|---|---|---|
| *… is an agent or a service account. Only people can be told.* | Agents and service accounts get no e-mail. | Remove them. |
| *… cannot see issues in this project.* | They are not a member, or their role does not show issues. | Remove them, or make them a member. |
| *… may not see other people's private issues, and these issues are private.* | The issues will be private, and they cannot open them. | Remove them, or give them a role with **View private issues of others**. |
| *… is no longer an active person you can see.* | The account is locked or deleted, or you may not see it. | Remove them. |
| *This person is no longer an active person you can see. Choose someone else, or nobody.* | The same, for **Assign new issues to**. | Choose someone else. |
| *This tracker has required fields in this project…* | The tracker cannot be used. | Choose another tracker. |

### The Unknown person chip

A person you may not see, or a deleted account, shows as **Unknown person**: Specivo does not tell
you who someone else put on the list. Remove the chip before you save, because a list that still
holds it is refused. A locked person you can see keeps their name, and the save refuses them with
the message above.

![An Unknown person chip in People to tell](../../assets/img/github-issue-mirror-unknown-person.webp)

## Private issues

Tick **Create as private issues** to keep the reports out of sight of most members. A private
mirrored issue can be opened only by:

- the person in **Assign new issues to**;
- administrators;
- members whose role has the project permission **View private issues of others** (the built-in
  Manager role has it) and shows all issues. See [Roles and permissions](../install/roles.md#permissions).

Everyone in **People to tell** must be one of these, or the save is refused. Changing the box away
from the tracker's own default needs the **Make issues private** permission.

### A private repository feeding a public project

When the GitHub repository is private and the Specivo project is public, the issues are **always
created private**, whatever the box says. The panel shows the box ticked and greyed out, with the
note *Always on for this repository: it is private, and this project is public.*, and a warning
above the form.

Specivo learns that the repository is private from GitHub's first delivery, so the warning appears
only after GitHub has sent something. The first mirrored issue is private all the same. Save the
panel again after that first delivery, so that **People to tell** is checked against private
issues: someone who cannot open them would not be told.

![The panel for a private repository connected to a public project](../../assets/img/github-issue-mirror-private-repo.webp)

## The text comes from outsiders

Anyone on the internet can open an issue in a public repository, or comment on one, so Specivo
treats the title, the description and copied comments as someone else's text:

- **It is marked.** The sidebar shows **Reported by** with a **GitHub** badge, which screen readers
  read as *Someone outside the project, writing on GitHub*. The MCP tools that AI agents use say so
  too: an issue's details name where it was mirrored from and that an outside user wrote it, issue
  lists, comment lists and search results add `[written by an outside user]`, and JSON answers carry
  `written_by_outside_user`. In the REST API a copied comment has `source` set to `forge`.
- **Mentions tell no one.** An `@login` in the title, the description or a comment does not notify
  anybody, and issue keys and words such as "fixes" trigger no commands.
- **Links are built by Specivo.** The links to the GitHub issue and the reporter's profile are made
  from the repository's address, not taken from the payload.
- **Images follow the [external images](../install/external-images.md) setting**, like any other
  image from another site. With [**Copied into Specivo**](../install/external-images.md#copy-images-into-specivo),
  Specivo asks for copies of up to 20 images when it creates the issue or copies a comment, so
  they are usually ready before anyone opens it. They stay even if the image, or the comment it was
  in, is deleted on GitHub.
- **Markdown is cleaned** the same way as everywhere else in Specivo: scripts and unsafe links are
  removed.

!!! warning "Outgoing webhooks pass the text on unmarked"
    An [outgoing webhook](webhooks.md) for issue events sends the mirrored issue's subject and
    description like any other issue's, without a mark that an outsider wrote them. A copied
    comment is sent as well, with `source` set to `forge`; a comment deleted on GitHub later cannot
    be taken back from the receiver, and a webhook delivery still being retried sends the old text. An automation that posts Specivo comments to GitHub must skip
    comments with this `source`, or it answers itself in a loop. If it feeds
    Slack, a chat bot or another automation, treat that text as untrusted there: a chat may turn
    words such as `<!here>` into a ping for everyone in the channel.

## Limits

- **Hourly limit.** One repository mirrors at most **60 issues an hour** by default. Further issues
  wait for the next hour and are counted in **Waiting to be processed**; they are created in order
  as the limit allows. The administrator can change the number with `ISSUE_MIRROR_ISSUES_PER_HOUR`
  (see [Configuration](../install/configuration.md#repository-integrations-and-webhooks)). The limit
  is kept in Valkey, so it applies only while `RATE_LIMIT_ENABLED` is on.
- **Hourly limit for comments.** One repository copies at most **300 new comments an hour** by
  default (`ISSUE_MIRROR_COMMENTS_PER_HOUR`), counted apart from issues. Further ones wait. Edits
  and deletions do not count.
- **Notifications.** For one issue, people are told of the first **20 things** the mirror writes
  within an hour: comments, edits, closing and so on. Later ones are written without telling
  anybody, so read the issue when a discussion on GitHub gets busy.
- **Backlog cap.** At most **1,000 issues** of one repository wait at a time, and as many changes to
  issues, counted apart. The same goes for new comments, edited comments and
  deleted ones, but only 100 of each may wait for an issue Specivo has not heard of. Past that, a new issue or comment
  is dropped without its text and counted in **Dropped in the last 30 days**. Redeliver it from
  GitHub later to mirror it.
- **Replayed issues** from the [script](#issues-that-are-already-open) count toward the hourly limit
  like any other. While **60 new issues** of the repository wait, Specivo takes no more replayed ones,
  so they never fill the backlog. Their requests have a limit of their own per minute.
- **One issue per GitHub issue.** A second delivery of the same GitHub issue is not mirrored twice.
  Redelivering a delivery that was already processed changes nothing.
- **Deletions of issues and comments Specivo does not have** are counted apart too, up to the same
  two numbers an hour. Further ones wait. What is deleted is not mirrored meanwhile, and its
  waiting text is removed at once.
- **Changes to issues** have a limit of their own per repository, as large as the one for other
  deliveries (`GIT_HOOK_RATE_LIMIT_PER_MINUTE`), so someone who edits an issue over and over does
  not hold up pushes and new issues. New and edited comments have another, and so have deleted
  issues and deleted comments. A delivery over the limit is refused; redeliver it from GitHub.

## In the delivery log

Issue events appear in the repository's
[delivery log](repositories.md#troubleshooting-with-the-delivery-log) with these details:

| Details | Status | What to do |
|---|---|---|
| Created *ACME-12* from *owner/repo#8*. | Processed | Normal. |
| … The default assignee can no longer be assigned issues here, so it was left unassigned. | Processed | The issue was created without an assignee. Choose another person in **Assign new issues to**, or give the person back the right to be assigned. |
| … The payload's issue link did not match the repository; Specivo built its own. | Processed | Normal; the link in the sidebar points to the real repository. |
| *owner/repo#8* is already mirrored as *ACME-12*. | Processed | The same GitHub issue arrived again. |
| *owner/repo#8* was mirrored before and its issue was deleted; it is not created again. | Processed | Someone deleted the Specivo issue; it stays deleted. |
| Issue mirroring is off for this repository; nothing was stored. | Ignored | Mirroring is off, or the integration is disabled. Turn it on, then redeliver the issues you want from GitHub. |
| Updated the subject and description from *owner/repo#8*. | Processed | Normal. |
| The subject of *owner/repo#8* changed, but the issue keeps its own. | Processed | Someone changed the field in Specivo, or the text comes from a private repository and the issue is public. |
| Nothing to change for *owner/repo#8*. | Processed | Normal. |
| … The tracker of rule 3 does not exist any more, so the default was used. | Processed | Change or remove the [rule](#rules-and-filters). The same for priorities, tags, statuses and people. |
| … The project has no open version with the milestone's name. | Processed | Create or reopen the version. The issue gets it with the next change of its milestone. |
| … The workflow does not let Git change the status. | Processed | Grant the **Issue mirror** role the transition in **Administration → Workflows**. |
| *owner/repo#8* is not mirrored: it has none of the wanted labels. | Ignored | Normal: a [filter](#rules-and-filters) leaves it out. |
| The change of *owner/repo#8* is older than what is already known. | Processed | Normal: a newer change arrived first. |
| *owner/repo#8* is not mirrored: it was opened before mirroring was turned on. | Ignored | Normal. To mirror it, redeliver its `opened` delivery from GitHub, or run the [script](#issues-that-are-already-open). |
| *owner/repo#8* waits for the delivery that creates it. | Accepted | Normal: a change arrived before the issue itself. It is applied after it. |
| *owner/repo#8* waits for the transfer event of its old repository. | Accepted | Normal for a transferred issue. If it stays so, check the webhook of the old repository. |
| The issue of *owner/repo#8* was moved to another project; it is not changed there. | Processed | Normal: Specivo follows an issue only in the project of the integration. |
| *owner/repo#8* was transferred, but the name and the id of its new repository belong to two connections of this project. | Ignored | One of the two connections has not received a ping yet, or was told a wrong repository id. Redeliver a ping to both, or rotate the secret of the wrong one, then redeliver this delivery. |
| *owner/repo#8* names an issue that belongs to another repository. | Ignored | Normal for issues of a repository that was renamed while it was disconnected. Otherwise GitHub does not send this, but someone who knows the webhook secret may have: [rotate it](repositories.md). |
| The repository was renamed from *owner/old* to *owner/new*. | Processed | Normal; it stands before what the delivery did. |
| The repository is now called *owner/new*, which another connection of this project already has. | Processed | The integration keeps the old name and goes on working. Remove one of the two connections. |
| Copied a comment on *owner/repo#8* to *ACME-12*. | Processed | Normal. |
| Updated a comment on *owner/repo#8*. | Processed | Normal. |
| Removed the text of a comment deleted on *owner/repo#8*. | Processed | Normal. |
| A comment on *owner/repo#8* changed, but the text changed in Specivo stays. | Processed | Someone changed the comment in Specivo. |
| The repository is private and the issue of *owner/repo#8* is not: the comment's text stays out of it. | Processed | Make the Specivo issue private to get new comments. |
| A comment on *owner/repo#8* waits for its issue. | Accepted | Normal: the comment arrived first. It waits about 10 minutes. |
| *owner/repo#8* was deleted on the forge before it was mirrored; no issue is created for it. | Ignored | Normal. |
| *owner/repo#8* was deleted on the forge before it was mirrored. | Processed or Ignored | Normal: a delivery about an issue that is already deleted on GitHub. |
| A comment on *owner/repo#8*, which is not mirrored. | Ignored | Normal for issues that were open before mirroring was turned on. Redeliver the comment once the issue is mirrored. |
| A comment on *owner/repo#8* was deleted; no copy of it was found. | Processed | Normal: it was not copied. If the message goes on about a transfer, look at the issue, and if the comment is there, remove its text by hand. |
| *owner/repo#8* was deleted on the forge (or transferred away); later changes are not taken over. | Processed | Normal: a change arrived after that. |
| Comments of this repository are not copied; nothing was stored. | Ignored | **Copy new comments from GitHub** is off. Turn it on, then redeliver the comments you want. |
| The payload does not describe a comment on an issue; nothing was stored. | Ignored | Normal: a comment on a pull request. |
| Issue action *pinned* is not mirrored; nothing was stored. | Ignored | Normal: pinning and locking are not followed. |
| The payload does not describe an issue; nothing was stored. | Ignored | A malformed issue event. |
| Issue mirroring was turned off before this delivery was processed. | Ignored | It was turned off while the issue waited. Turn it on and redeliver the issue. |
| The hourly limit of *60* mirrored issues (or *300* comments) is reached; this one waits about *N* min. | Accepted | It is created when its turn comes. |
| Too many issues (or comments) wait already; this one was dropped. Redeliver it on the forge later. | Ignored | The [backlog cap](#limits) was reached. |
| The issue (or comment) was deleted on the forge before this was mirrored. | Ignored | Normal: its text was not kept. |
| Processing failed: … Attempt *N* of 5 in *S* s. | Accepted | A passing error; it is tried again on its own. |
| Processing failed: AppError (tracker_requires_metadata). It is not retried. | Failed | The tracker gained required fields. Choose another tracker in the panel, save, then redeliver the issue from GitHub. |
| Processing failed: … It is not retried. | Failed | Another lasting error, for example Git may no longer add issues in the project. Save the panel again, then redeliver the issue from GitHub. |
| Processing failed: … Gave up after *N* attempts. | Failed | Every attempt failed. Redeliver the issue from GitHub once the cause is fixed. |

## What's next

- [Repository integrations](repositories.md): commits, pull requests and the delivery log
- [Outgoing webhooks](webhooks.md): send Specivo's events to other systems
- [External images](../install/external-images.md): how images from other sites are shown
- [Roles and permissions](../install/roles.md): who may see private issues
