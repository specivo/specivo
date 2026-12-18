---
description: Create, limit, rotate, and revoke Specivo API keys for AI agents — the spv_ key format, project limits, and using a dedicated Agent service account.
---

# API keys & scopes

An AI client connects to Specivo with an **API key** — a secret string that authenticates it as a
specific user. Keys are how you give an agent access without sharing a password, and how you take
that access away again.

## Create a key

1. Open **Your profile → API keys** (`/my/api-keys/`).
2. Click **New API Key** and give the key a clear name (for example, `claude-code` or `ci-agent`).
3. Optionally, tick the projects the key should be limited to under **Limit to projects
   (optional)** (see [Limit a key to some projects](#limit-a-key-to-some-projects)). Leave every
   box unticked for a key that reaches all projects you can see.
4. Click **Create key**, then copy the key when it's shown. It looks like `spv_your_api_key_here`,
   a string that always starts with `spv_`.

![Your API keys page, with the create form limiting a new key to two projects](../../assets/img/my-api-keys.webp)

The **Projects** column of the key list shows what each key reaches: **All projects**, or
**Limited to:** followed by the project keys.

!!! warning "Copy the key now"
    The full key value is shown only once, at creation. Specivo stores it hashed and cannot display
    it again. If you lose it, revoke the key and create a new one.

### Creating keys with a key

`POST /api/v1/my/api-keys/` also works with an API key, for the key's own account. The new key can
never outlive or outreach the key that creates it:

- **Expiry.** Leave `expires_at` out and the new key expires when the calling key does; a later
  date answers `422` on `expires_at`.
- **IP allowlist.** Leave `ip_allowlist` out (or empty) and the new key gets the calling key's
  allowlist; an address or network outside it answers `422` on `ip_allowlist`.

A service account cannot create keys for itself with a key (`403 api_key_not_allowed`): an
administrator signed in creates them (**Admin > Users**, or `POST /api/v1/admin/users/{id}/api-keys/`).
A key can switch keys of its account off (`PATCH /api/v1/my/api-keys/{id}/` with
`"is_active": false`), but not back on: that needs you signed in (`403 api_key_not_allowed`).

## What a key can reach

Any active key works over both the REST API and the MCP server; there is no separate MCP scope to
select. What the key can do is decided by its owner's permissions, and optionally by a project
limit (below).

A key never grants *more* than its owner already has. The agent acts as the user the key belongs to,
so it inherits exactly that user's project roles and permissions — no project membership, no access.

## Limit a key to some projects

A key can be limited to some projects when it is created. In the create form, tick those
projects in the **Limit to projects (optional)** list. It lists the projects you can see; with more
than 15 a filter box above the list finds them by key or name. The line under the list says what
the key will reach: "Nothing ticked" means every project you can see, otherwise it names the ticked
projects.

Over the REST API, pass `scopes` in the body of `POST /api/v1/my/api-keys/`, naming each project
by key or by id:

```json
{
  "name": "ci-agent",
  "scopes": {"projects": ["ACME", "OPS"]}
}
```

The key then reaches only those projects, over the REST API, the web pages and MCP alike, even when
its owner can see more:

- everything in another project behaves as if it did not exist: reading or listing it, searching
  it, and writing to it all answer **not found**, and lists, search results, relations, history
  entries and people pickers leave it out;
- a key of an administrator keeps its administrator rights inside its projects only, and cannot
  use instance-wide administration (`403`);
- a limited key cannot manage API keys, sessions or the password of its owner (`403`), so it
  cannot create itself an unlimited key.

Leave `scopes` out for a key that reaches every project its owner can. The request is refused
(`422`, on the `scopes` field) when the list is empty, when `scopes` holds anything but
`projects`, or when a project does not exist or is one you cannot see. Up to 200 projects can be
named.

Specivo stores the limit as project ids, so renaming a project key does not change what the key
reaches. The key list (`GET /api/v1/my/api-keys/`) shows the limit as `project_keys`, for example
`["ACME", "OPS"]`, or `null` for a key that is not limited. A project deleted later drops out of
the list; a key whose projects are all gone reaches nothing.

An administrator can create a limited key for a service account the same way: on the account's
page in **Admin → Users**, which has the same project list under the key name, or through
`POST /api/v1/admin/users/{id}/api-keys/` from a signed-in session. There the list holds every
project and the projects only have to exist: the account can be added to them afterwards, and the
key never reaches more than the account's own roles allow. The account's key list shows the limit
the same way.

The limit is fixed when the key is created. To change it, create a new key and revoke the old one.

## Use a dedicated service account

Issuing an agent a key from your own personal account works, but it mixes the agent's actions in
with yours and ties its access to your login. The cleaner pattern is a **dedicated service account**:

1. Create a separate user (for example, `agent` or `claude`) for the automation.
2. Add that user to the relevant projects with the **Agent** role, which is built for API and
   automation accounts.
3. Generate a key from that account and hand it to the client.

This keeps the agent's audit trail and permissions distinct from any person's, and lets you adjust
or revoke its access without touching real users' accounts. An administrator can change the account's
email address on its page, for example to a team mailbox, and the account still gets no password
(see [Administrators](../getting-started/your-profile.md#administrators)).

An issue assigned to a service account is marked **Agent** in the issue sidebar and in the assignee
pickers, and shows on the dashboard under **Assigned to agents**. To bill the agent's AI usage through
a person's accounts and plans, an administrator sets who the account **works for** (see
[Agents billed through the person they work for](../install/ai-billing-accounts.md#agents-billed-through-the-person-they-work-for)).

An agent that works for a person never does more than that person could. To create, edit, move or
delete an issue, comment on it, create, edit, rename, move, protect, delete or restore a wiki page,
relate issues, work with meetings, change a recurring pattern or one of its occurrences, or log time
(by hand or with a timer; *Log time*), both the
agent's account and the person need the permission in the project and must be able to see the issue
or page. A move needs it in both projects. To edit or delete a time entry, the person must be able to
make that change too: the person's own entries and the ones the agent logged need *Log time*, anybody
else's (another agent's included) need *Edit any time entry*. The person must also be able to open the
entry (for an entry the agent logged: see its issue).
To edit, exclude, include or delete an AI usage entry, a similar rule holds: the person's own
entries and the ones in the agent's name need *Log AI usage* (or *Edit any AI usage entry*),
anybody else's need *Edit any AI usage entry*. The person must see the entry's issue (also on
their own entries, which they could change themselves without it) and, except for the agent's own
entries, be able to open the entry. Moving an entry needs the person's *Log AI usage* in the new
project (*Log AI usage for others* for anybody else's entry) and the new issue in sight. An
unassigned entry (no project) of anybody else is for an administrator agent of an administrator
only.
Logging new AI usage follows the same rule, over the REST API, with `specivo_log_ai_usage` and in
what the AI usage reporter sends with the agent's key: usage in
the person's name or the agent's needs the person's *Log AI usage* in the project, anybody else's
*Log AI usage for others*, and the person must see the issue (also when the reporter sends usage
again that is already stored on an issue). Unassigned usage of the person or the
agent needs nothing more; anybody else's is for an administrator agent of an administrator only.
When the reporter sends a batch, only the refused usage is turned away (with the error `forbidden`);
the rest of the batch is stored. An issue or project the reporter only guessed (from the agent's
session, a branch, a commit or the repository) that the person cannot reach is skipped with a warning, and the usage
is stored without it.
Where the person may not log usage for others, the agent gets the same refusal for every other
login it names in `on_behalf_of`, so it cannot tell which accounts exist.

It also reaches only the projects the person can open. A private project the person is not a member
of answers **not found** to the agent (404 over the REST API), for the project itself, its members,
versions, sprints, tags, metadata schemas, saved filters and wiki and every change there, and it is left
out of the agent's project list, even when the agent's own account is a member. The refusal is
recorded in the [audit log](../install/audit-log.md#what-is-recorded) as `on_behalf_of_refused`.

The other changes around an issue follow the rule the agent itself is held to, checked for the
person as well, and the person must always be able to see the issue:

- editing a comment, or adding and removing its files: *Edit any comment*, or *Edit own comments*
  on the person's own comment or one the agent wrote for that person (a comment the agent wrote
  while it worked for somebody else is not theirs); a private comment must be one the person may
  read;
- resolving or reopening a thread: *Edit issues*, unless the issue is the person's own (see
  [Issues an agent creates for a person](#issues-an-agent-creates-for-a-person)) or is assigned to
  the agent;
- adding a file to an issue: *Edit issues* or *Add comments*, or *Create issues* on an issue the
  person created or the agent created for them; changing or deleting a file: the same
  for the person's own files and the agent's, and for anybody else's the right to manage the files
  there (*Edit issues* on an issue, *Edit any comment* on a comment); a wiki page's files take
  *Create and edit wiki pages*;
- tagging an issue, and detaching or moving a linked commit or pull request: *Edit issues* (a move,
  on both issues; a bulk tag change, on every issue in it);
- reacting to a comment, and watching or unwatching an issue: only seeing the issue (and reading the
  comment).

Tagging a wiki page takes *Create and edit wiki pages*, and the person must be able to see the page.

Two fields of an issue are judged for the person as well:

- the privacy flag: creating an issue, or saving a recurring pattern, whose privacy differs from its
  tracker's default, and changing an issue's privacy (also in a bulk edit), need *Make issues
  private* for the person as well as for the agent;
- the assignee: on an issue, as a recurring pattern's default assignee or rotation, and in an
  occurrence override, the agent may only name somebody its person could assign (an active member
  of the project the person may see in the user lists). An assignee the person could not name gets
  the usual `422 invalid_assignee`, and a rotation keeps only the people the person could assign.

These changes to a project's setup need the same permission for the person as for the agent:

- creating, editing or deleting a version: *Manage versions*;
- creating, editing, deleting, starting or completing a sprint: *Manage sprints*. Completing a
  sprint moves its open issues to another sprint or the backlog; that is part of the sprint, so the
  person needs no *Edit issues* for it, just as the agent does not;
- creating, renaming or deleting a project tag, creating, editing or deleting a metadata schema
  (enabling or disabling a metadata preset included), and changing the project's settings, modules
  or members, or the parent project (then in the new parent too): *Manage project settings*;
- creating, editing, deleting or testing an outgoing webhook, connecting, editing or disconnecting a
  repository or rotating its secret, creating, editing or deleting a billing rate (where a module
  adds billing rates), changing the project's search language or reindexing it, running concept
  extraction now, and rebuilding the project's link graph: *Manage project settings*;
- picking a role for `$git` other than the Automation role when merge automation is on: *Manage
  members*.

Otherwise the request is refused with
403 `on_behalf_of_not_permitted`, nothing is saved (a refused upload leaves no file), and the
[audit log](../install/audit-log.md#what-is-recorded) records `on_behalf_of_refused`. The issues a
recurring pattern generates later are checked for the person too: if they can no longer add issues
in the project, or no longer hold *Make issues private* there for a pattern whose privacy differs from
its tracker's default, the occurrence is skipped (see
[Recurring tasks](../projects/recurring-tasks.md#through-an-ai-agent)). So are the commands in the
agent's commits (`Fixes ACME-12`, `ACME-12 @2h`) when an administrator verified its committer address
(see [Commit commands](../integrations/repositories.md#commit-commands)). An agent that works for
nobody keeps the rights of its own roles.

Work that runs later in the agent's name follows the same rule. Concept extraction switched on by
an agent runs, and is paid for, only while the person the agent works for may still manage the
project. A repository an agent connected with the scope "this project and its subprojects" reaches
a subproject only while that person may manage the subproject too.

Workflow rules (which status changes are allowed, read-only and required fields) bind both as well:
a status change or a field edit must be allowed by the agent's roles and by the person's. If the
agent's own roles forbid it, the agent gets the usual workflow error. If only the person's roles
forbid it, the request is refused with 403 `on_behalf_of_not_permitted` and audited as above, without
listing the person's allowed statuses. In a bulk edit such an issue is listed under failed with that
code, and a date cascade marks it as blocked. The administrator bypass of workflow rules applies only
when the person is an administrator.
The statuses offered to the agent (the status picker, `GET /api/v1/issues/{key}/allowed-statuses/`
and the MCP issue tools) are only those both workflows allow.

### What the agent can read

An agent that works for a person reads only what both of them may see. This covers issues, wiki
pages, search hits (decisions included), time and AI usage entries, excerpts, and the names of
users: in autocomplete, on boards and issue pages, in notifications, activity, watchers, the
calendar and meeting participants. The agent always sees its own name.

Something the person may not see answers as if it did not exist: `404` over the REST API, *not
found* over MCP, and nothing in lists and search. If the person is deactivated, the agent reads
nothing, and lists no user but itself. An agent that works for nobody reads what its own roles show
it.

A file the agent uploads, and time it logs, record the person it worked for. They count as that
person's own only: after the agent is moved to another person, the new person needs their general
rights (for example *Edit any time entry*) to change them. Time an agent logs with a commit command
is stored with the source `commit` (see
[Log time from a commit](../projects/time-tracking.md#log-time-from-a-commit)).

### Issues an agent creates for a person

An issue the agent creates while it works for a person (through the REST API, over MCP or from one of
its recurring patterns) is recorded as created for that person, and the person is never changed
afterwards. Such an issue is the person's own, exactly like one they created themselves:

- where the person's role shows them only their own issues, they see it in the issue list, in
  search, on its page and in live updates; whatever their role's visibility, they also see it when
  it is private;
- they may resolve and reopen its threads without *Edit issues*, and add files to it with *Create
  issues* alone, in their own browser session as well as through the agent.

For the agent, an issue it created is its own only while it works for the person the issue was
created for:

- when an administrator makes the agent work for somebody else, the issues it created for the
  previous person stop being its own. Where its role shows only its own issues it no longer sees
  them, and whatever its role it no longer sees the private ones. Its new person gets no authorship
  rights on them (resolving threads, adding files) through it. It still sees and works on them in
  every other way its roles allow, for example when they are assigned to it or, for issues that are
  not private, when its role shows all issues. An issue its new person may not see is hidden from
  the agent too (see [What the agent can read](#what-the-agent-can-read)). The agent's page under
  **Administration → Users** warns when the agent is assigned to such issues, lists them, and
  offers **Unassign the agent from them**, which records each change in the issue's history;
- an agent that works for nobody keeps the issues it created while it worked for nobody;
- an issue that records no person (created by an agent that worked for nobody, or older than this
  record and not filled in by the upgrade) is nobody's own through the agent: an agent that works
  for a person does not count it as its own.

Nobody else sees more because of it. A recurring pattern records the
person too, when the agent saves it: its occurrences are always created for that person, never for
the one the agent works for later. While the agent works for somebody else (or for nobody), the
pattern's due occurrences are skipped with the reason `on_behalf_of_reassigned`, so the new person
never gets issues written for the old one. The series resumes when the agent works for that person
again, when the agent edits the pattern again (for its new person), or when someone takes the series
over (see [Recurring tasks](../projects/recurring-tasks.md#through-an-ai-agent)).

### Administrator agents follow their person

A service account that is an administrator keeps its administrator rights only while the person it
works for is an administrator too. Working for anybody else, it acts with its own roles alone: it
sees only the projects, issues and saved filters its roles show it (and of those, only what its person
can open). The administration API (roles,
workflows, groups, users, settings, anonymous access, search and link graph administration,
creating, deleting or archiving a project), a project's concept extraction and the administrators'
AI spend tools over MCP (other people's subscriptions, billing accounts and claims, company plans)
refuse it with 403 `on_behalf_of_not_permitted`, recorded in the
[audit log](../install/audit-log.md#what-is-recorded) as `on_behalf_of_refused`. The
person's administrator flag is read on every request, so taking it away from the person takes it
away from the agent at once. An administrator agent that works for nobody keeps its rights.
Notifications follow the same rule: such an agent gets none about issues or private notes its
roles do not show it, and its notification list and unread counts leave out any it got earlier.
The account's page in **Admin > Users** says so under **Works for** while its rights are held back.

An administrator agent can never approve, reject or mark paid the AI reimbursement claim of the
person it works for, even when that person is an administrator: another administrator decides it.

To keep the two in step, Specivo refuses to set an administrator agent to work for a person who is
not an administrator (`422 works_for_admin_agent` from `PUT /api/v1/admin/users/{id}/works-for/`,
and a message on the account's page), and `python -m specivo.cli.admin create` refuses to make a
service account an administrator while it works for such a person. Make the agent work for an
administrator, or for nobody, first.

Only an administrator signed in to Specivo can change who an agent works for. An API key gets `403`
with the code `api_key_not_allowed`, whoever the key belongs to, so an agent cannot clear its own
**Works for**, or another agent's, to keep its administrator rights after its person loses theirs.
For the same reason a key cannot grant rights to its own account: it cannot put its account into a
group, give its account a project membership or change the roles of one, directly or through a
group it is in, or change the permissions or visibility of a role its account holds (the
**Non member** role included). To give up roles, remove the membership instead. The same goes for
the key's person and the other agents of that person (every service account that works for the same person; for a
person's own key, that person's agents) and for every administrator agent, so two agents cannot
grant each other rights that would outlive their person's demotion. A key can still give an agent
of another person a group or a project membership, so provisioning agents keeps working. Each refusal is recorded in the [audit log](../install/audit-log.md#what-is-recorded) as
an API request with status `403`.

!!! tip "Match the role to the job"
    The agent can only do what its account's role allows. Give the service account a read-only role
    on projects where the agent should look but not touch, and a write-capable role only where you
    want it to make changes. See [What agents can do](capabilities.md).

## Rotate and revoke keys

Treat API keys like passwords: rotate them periodically, and revoke any key you no longer use or
suspect is exposed. To rotate, create a new key, update the client's configuration to use it (see
[Connecting an AI client](connecting.md)), then revoke the old one.

!!! warning "Revoking takes effect immediately"
    Revoking a key cuts the agent off at once — its next request fails. If a connected agent is in
    the middle of work, it stops being able to read or write as soon as you revoke. Have the
    replacement key in place before revoking the old one to avoid an interruption.

Keys can also be switched off for you. Deactivating an account switches off all of its keys, and
so does a back-channel logout from an identity provider set to **End all of their sessions and
switch off their API keys**, for a person who signs in only through single sign-on (see
[What a back-channel logout ends](../install/single-sign-on/index.md#what-a-back-channel-logout-ends)).
Signing in again does not switch them back on: do that on your API keys page, or create new ones.

## What an administrator's key cannot do

A key belonging to an administrator can run most administration through the API: reading users,
locking or deactivating an account, revoking keys, project and workflow settings. It cannot do
anything that hands out a way to sign in or to act as somebody else, or that widens what the key's
own account or an agent may do. These need an administrator
signed in to Specivo, and a key gets `403` with the code `api_key_not_allowed`:

- resetting a user's password (`POST /api/v1/admin/users/{id}/reset-password/`);
- creating any account other than a service account (`POST /api/v1/admin/users/`): a person, an
  administrator, or an account with a password. A key can still create service accounts for
  agents (`is_service_account: true`, no password);
- unlocking or reactivating an account (`POST /api/v1/admin/users/{id}/unlock/`,
  `.../reactivate/`, and the **Reactivate** button when called with a key);
- creating an API key for a user (`POST /api/v1/admin/users/{id}/api-keys/`);
- changing who a service account works for (`PUT /api/v1/admin/users/{id}/works-for/`);
- granting rights to the key's own account, to another agent of the same person or to an
  administrator agent: adding it to a group (`POST /api/v1/admin/groups/{id}/users/`), or adding
  or changing a project membership held by it or by a group it is in
  (`POST /api/v1/projects/{key}/members/`, `PATCH /api/v1/projects/{key}/members/{type}/{id}/`),
  or changing the permissions or visibility of a role it holds (`PATCH /api/v1/admin/roles/{id}/`).
  The same changes for other accounts and roles, renaming a role, and leaving a group or a
  project, still work with a key;
- opening access to everyone: making a private project public (`PATCH /api/v1/projects/{key}/`
  with `"is_public": true`), adding to what anonymous visitors may read in a project
  (`PATCH /api/v1/admin/projects/{key}/anonymous-permissions/`) and turning anonymous access on
  (`PATCH /api/v1/admin/settings/anonymous-access/`). Making a project private, removing anonymous
  permissions and turning anonymous access off still work with a key;
- changing single sign-on: creating, editing or deleting identity providers and their group
  mappings, and saving the authentication settings (see
  [Single sign-on](../install/single-sign-on/index.md#offboarding-people)).

So a leaked administrator key cannot turn itself into a signed-in session, for example by resetting
another administrator's password, and cannot add an identity provider that makes its users
administrators. Taking access away stays possible with a key, so incident automation keeps working.
