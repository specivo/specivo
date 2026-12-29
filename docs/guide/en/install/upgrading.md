---
description: Upgrade Specivo — bump SPECIVO_VERSION, pull, and restart. Migrations run automatically. Back up first and roll back by pinning the previous tag.
---

# Upgrading

Upgrading Specivo means moving to a newer `specivo/specivo` image. The container entrypoint applies
any new database migrations on startup, so an upgrade is usually two commands.

!!! warning "Back up before every upgrade"
    Migrations can change the database schema and are not always reversible. Take a database dump
    and back up `SPECIVO_DATA_DIR` **before** you pull a new image. See
    [Backup & restore](backup-restore.md). If anything goes wrong, that backup is your way back.

## 1. Choose the target version

Pin the release you want in `.env` so the upgrade is deliberate:

```bash
# .env
SPECIVO_VERSION=0.1.11
```

Using `SPECIVO_VERSION=latest` always pulls the newest published image. That is fine for trials, but
for a deployment you rely on, pin an explicit tag so you know exactly what is running.

## 2. Pull and restart

```bash
docker compose pull
docker compose stop api celery-worker celery-embeddings celery-media celery-beat
docker compose up -d
```

`pull` fetches the new image; `stop` stops the app containers so that none is running while the
one-shot `init-data` service prepares the data directory; `up -d` recreates the containers. On startup the entrypoint waits for
the database and applies any new migrations automatically — you do not run a migrate step yourself.

Watch the API logs to confirm a clean start:

```bash
docker compose logs -f api
```

When the `api` service reports healthy, the upgrade is done.

## Rolling back

If the new version misbehaves, roll back by pinning the previous tag and restarting:

```bash
# .env
SPECIVO_VERSION=0.1.10      # the version you were on before

docker compose pull
docker compose up -d
```

!!! danger "A schema migration may require restoring your backup"
    If the failed upgrade already applied a migration, the database schema may be ahead of the older
    image and the rollback alone will not be enough. In that case, restore the database dump and
    `SPECIVO_DATA_DIR` you took before the upgrade, then start the older image. This is exactly why
    the pre-upgrade backup is mandatory.

## Tips

- Upgrade one minor version at a time on production rather than jumping many releases at once.
- Read the release notes for the version you are moving to before you pull.
- After upgrading, do a quick smoke test: sign in, open an issue, run a search.

## Upgrading PostgreSQL {#upgrading-postgresql}

Each Specivo release supports the current and the previous PostgreSQL major, and a major is
dropped only in a release whose notes here say so. A new release can change the bundled default
to the newer major; you can stay on the previous one with one line in `.env` until you upgrade.

| PostgreSQL | Status |
|---|---|
| 18, 19 | Tested and supported. The bundled default is 19 (since 0.17.0). |
| below 18 | Not supported since 0.19.0. Specivo refuses to start. |

This section is about the **bundled** database (the `db` service). With your
[own database](configuration.md#external-database-and-redis), upgrade it with your provider's
tools, then check it and rebuild the search index once, as described in
[Upgrading an external database](configuration.md#upgrading-an-external-database).

### Why a script

The database image keeps each major's files in its own subdirectory of the data directory
(`<SPECIVO_DATA_DIR>/postgresql/18`, `.../19`). A new major cannot read the files of an older one,
so the data has to be dumped and restored. If you only change `SPECIVO_PG_IMAGE`, the database
refuses to start, the app stays down, and the `db` log says:

```text
Specivo: this image runs PostgreSQL 19, but the data directory holds: /var/lib/postgresql/18/docker (PostgreSQL 18)
  Starting would create an empty database, so the database does not start.
```

Set `SPECIVO_PG_IMAGE` back and run `docker compose up -d` to start as before, then use the script.

### Before you start

- **Back up**, as before every upgrade (see [Backup & restore](backup-restore.md)).
- **Layout**: the script moves a database kept in the layout of PostgreSQL 18 and later
  (`<SPECIVO_DATA_DIR>/postgresql/18/docker`), which is what Specivo has shipped since it bundles
  PostgreSQL 18. It refuses other layouts.
- **Server settings** are not carried over: the new server starts with the image's defaults. If
  you changed settings with `ALTER SYSTEM` (the script warns about these) or edited
  `postgresql.conf` or `pg_hba.conf` by hand, set them again afterwards.
- **Disk space**: the script needs about twice the size of `<SPECIVO_DATA_DIR>/postgresql/18`
  free on the same disk, plus 512 MB: one copy for the dump, one for the new database. It checks
  this before it changes anything.
- **Downtime**: Specivo is offline from the dump until it runs on the new database. For a small
  instance that is under a minute (a 75 MB database took 31 seconds in our test); it grows with
  the size of the database. The search index is rebuilt at the end, while Specivo is already
  running again.

### Run the upgrade

Offline bundles of releases before 0.18.0 do not include `scripts/pg-upgrade.sh`. If your bundle
is older, take the script from a clone of the repository at your release's tag (for 0.17.0:
`git show v0.17.0:scripts/pg-upgrade.sh > scripts/pg-upgrade.sh && chmod +x scripts/pg-upgrade.sh`),
or use the bundle of 0.18.0 or later, which contains it.

From the Specivo directory (the one with `docker-compose.yml` and `.env`), with the stack
running on the old major:

```bash
scripts/pg-upgrade.sh pgvector/pgvector:pg19
```

It asks for confirmation (`--yes` skips the question), then:

1. Checks that the new major is newer, that no database of it exists yet, and the free disk space.
2. Stops the app containers (`nginx`, `api` and the Celery workers) and leaves `db` running.
3. Dumps the roles and the database (`pg_dump`, custom format) into
   `<SPECIVO_DATA_DIR>/postgresql/pg-upgrade`.
4. Starts the new major beside the old one, restores the dump into it and runs `ANALYZE`.
5. Compares the row count of every table and the database migration revision between the old and
   the new database, and runs the [database check](configuration.md#database-check) against the
   new one. Any difference stops the script before anything is switched.
6. Moves the new database into place (`<SPECIVO_DATA_DIR>/postgresql/19`), sets
   `SPECIVO_PG_IMAGE` in `.env` (the previous file is kept as `.env.before-pg-upgrade`), starts
   Specivo and rebuilds the search index.

PostgreSQL 19 stems some words differently from 18 (in English, for example, *organization* and
*biologist*), and the restored search index still holds the stems of 18: that is why the script
rebuilds it. If that last step fails, run the script again, or rebuild by hand with **Reindex
now** under **Administration → Settings** or `docker compose exec api python -m specivo.cli.reindex_fts`.

If the script stops with an error before it switches, your old database is as it was: fix the
cause and run the script again, which starts over from a new dump, or start Specivo on the old
database with `docker compose up -d`. If it stops after the switch, run it again: it finishes the
last steps, once it has checked that the old database did not change in the meantime.

### Roll back

The script only reads the old database, and leaves its directory in place. To go back:

```bash
docker compose stop nginx api celery-worker celery-embeddings celery-beat
# .env
SPECIVO_PG_IMAGE=pgvector/pgvector:pg18
docker compose up -d
```

Anything written in Specivo after the upgrade is not in the old database. Once you have rolled
back and used Specivo, the new database is out of date: the `db` service then refuses to start it,
and the script refuses to reuse it. Before you upgrade again, move it away, for example rename
`<SPECIVO_DATA_DIR>/postgresql/19/docker` to `docker.old` (as root).

### Free the space

When Specivo has run well on the new major for a while, delete the old major's directory and the
dump (the files belong to the database container's user, so as root):

```bash
sudo rm -rf <SPECIVO_DATA_DIR>/postgresql/18 <SPECIVO_DATA_DIR>/postgresql/pg-upgrade
```

After that there is no way back except your backup.

## Upgrading to 0.23.0

Read routing stays as before unless you configure a [read replica](configuration.md#read-replica).

### Comments of mirrored GitHub issues (migration `0242`)

Repositories that mirror issues now copy new comments as well (see
[Comments](../integrations/github-issue-mirror.md#comments)). This is on by default, but nothing
arrives until the GitHub webhook also sends **Issue comments**: tick it under **Settings →
Webhooks** of the repository on GitHub. To keep comments out, clear **Copy new comments from
GitHub** in the mirror panel. One repository copies at most `ISSUE_MIRROR_COMMENTS_PER_HOUR`
comments an hour (default 300). Restart `celery-worker` with the upgrade.

### Rules for mirrored GitHub issues (migration `0244`)

Mirrored issues can take their tracker, priority, tags, assignee, version and status from GitHub
(see [Rules and filters](../integrations/github-issue-mirror.md#rules-and-filters)). Nothing changes
until you add rules. If your instance has workflow rules, grant the **Issue mirror** role the
transitions you want under **Administration → Workflows**. A downgrade removes the rules from the
settings. Issues keep the values they have.

### Search in meetings and chats (migration `0254`)

Search now also finds what was said in [meetings and chats](../issues/finding.md#meetings-and-chats).
Transcripts and chats you already have are indexed by `celery-worker` when it starts, in the
background; there is nothing to run. With an embedding model, `celery-embeddings` then embeds what
is not older than 12 months. To embed everything or nothing, set
[`CONVERSATION_EMBEDDINGS`](semantic-search.md#what-gets-indexed) to `all` or `off` before the
upgrade. Restart `celery-worker`, `celery-embeddings` and `celery-beat` with the upgrade. A
downgrade removes the index; the transcripts and chats stay.

### Conversations expire (migration `0259`)

Once a day, chats older than 24 months and e-mail conversations older than 36 are now deleted for
good. Meeting transcripts are kept unless you set a limit. To keep chats longer, set
`CONVERSATION_RETENTION_CHAT_MONTHS` (`0` keeps everything) before the upgrade, and see
[How long conversations are kept](configuration.md#conversation-retention). Restart `celery-worker`
and `celery-beat` with the upgrade. A downgrade removes legal holds and the days set for single
chats; what has expired stays deleted.

### Erasure requests (migration `0260`)

An administrator can [erase one person](configuration.md#erasure-requests) from chats and meetings.
Restart `celery-worker` and `celery-beat` with the upgrade, because they do the work. A downgrade deletes the
reports and the blocks, so erased people are recorded again; it brings no erased text back.

### Edit history of replaced transcripts (migration `0264`)

Replacing a meeting's transcript now deletes the edit history of the old one for good, and the
upgrade does the same for transcripts that were replaced before. This includes text hidden by a
redaction of the old transcript. The current transcript and its history stay, and so do import dates
and authors. To keep the old history of a meeting, set a
[legal hold](configuration.md#legal-hold) on it before the upgrade if your version has them, or take a
backup: a downgrade does not bring the text back.

## Upgrading to 0.22.0

### Images from other sites are blocked

Markdown images stored on other sites no longer load. Readers see a link to the image instead, so
their browsers do not contact the other site. The Content-Security-Policy already refused these
images, so they showed as broken before. To show images from sites you trust, list them under
**Admin → Settings → External images** (see [External images](external-images.md)).

### Images from other sites can be copied into Specivo (migration `0229`)

The external images setting has a third mode, **Copied into Specivo**: the worker downloads each
image once and pages show that copy. Migration `0229` adds the table for the copies; the migration
runs with the usual upgrade. Nothing changes until an administrator chooses the mode. The total size
of all copies is limited by `EXTERNAL_IMAGE_COPY_QUOTA_MB` (default 1024), and `EXTERNAL_IMAGE_COPY_BATCH`
(default 10) sets how many are downloaded each minute. Restart `celery-beat` with the upgrade, as usual.

### Permission to see other people's private issues (migration `0231`)

The new project permission **View private issues of others** lets a role's members see private
issues they do not own, when the role shows all issues. Migration `0231` adds it to the built-in
Manager role when its permissions are listed one by one; no other role with a list of permissions
gets it.

Every role with **Full access** holds it too, as it holds every permission, not only Manager: after
the upgrade, the members of every Full access role see other people's private issues, and so do
the agents and the built-in Git account if they hold such a role (merge automation never moves a
private issue, whatever role the Git account holds). The migration logs the Full access roles other
than Manager and the service accounts that hold one. To find them yourself:

```sql
SELECT name FROM roles WHERE permissions ? '*';
```

To keep a Full access role from showing private issues, untick **Full access** on its page in
**Administration → Roles** and tick the permissions it needs one by one, leaving **View private
issues of others** off. To give the permission to another role, tick it under **Issues** (see
[Roles](roles.md#permissions)).

### Repository deliveries are retried (migration `0232`)

Every repository webhook delivery (pushes, pull requests, CI and the rest) that fails on a
temporary error is now tried again: up to 5 attempts that actually started, waiting 1, 5, 15 and
60 minutes between them. The sweeper runs every 60 seconds, so restart `celery-beat` with the
upgrade. A `failed` delivery is final; a forge redelivery starts it over. Deliveries that still wait
for a try are never purged by the delivery log's clean-up.

### GitHub issue mirroring (migration `0232`)

A GitHub repository connected on a project's **Repositories** tab can now create a Specivo issue for
each new GitHub issue (see [Mirror issues from GitHub](../integrations/github-issue-mirror.md)).
Nothing is mirrored until someone turns it on for a repository. Migration `0232` adds the link table
and the system role **Issue mirror**, which the Git service account holds while a repository
mirrors issues; if a role of that name exists already, the new one is called **Issue mirror
(system)**. The GitHub webhook must also send **Issues** events. One repository mirrors at most
`ISSUE_MIRROR_ISSUES_PER_HOUR` issues an hour (default 60). Restart `celery-worker` and
`celery-beat` with the upgrade.

### Incoming mail and replies by e-mail (migrations `0206`, `0226` to `0228`, `0230`)

People can answer issue notifications by e-mail once an administrator sets up incoming mail (see
[Incoming mail](incoming-mail/index.md)). It is off until it is turned on under **Admin → Incoming
mail**, and nothing is stored or processed before that. The migrations add the message log, the
reply address keys, the refusal notices and the source of a comment; they run with the usual
upgrade. Raw mail is kept under `MAIL_IN_STORAGE_DIR` (default `data/mail_in`, on the data volume),
and the other limits are the `MAIL_IN_*` settings (see [Incoming mail](configuration.md#incoming-mail)).
The bundled nginx has a new location, `/api/v1/mail/inbound/`; if you run your own copy of
`nginx/default.conf` or another proxy in front, see [HTTP source](incoming-mail/http-source.md).
Restart `celery-beat` with the upgrade: it schedules the mailbox polling and the clean-up.

### Classes and ids in Markdown

Rendered Markdown now keeps only the CSS classes Specivo's own renderer sets; a class written in raw
HTML is dropped. Code highlighting, Mermaid diagrams and the wiki tables of contents work as before.
Heading and anchor ids get the prefix `user-content-`, and links inside the same text are updated to
match. Bookmarks and links from elsewhere to a heading, such as `#install`, need the prefix:
`#user-content-install`.

### One stored form for email domains (migration `0233`)

Account email addresses are now stored with the domain in lower-case IDNA form (`user@bücher.example`
is stored as `user@xn--bcher-kva.example`); the part before `@` is kept as written. Both forms of an
address now count as one, at sign-in, for SSO and SCIM matching, and in the "address already taken"
checks. Migration `0233` rewrites the stored addresses in batches and never merges accounts. If two
accounts hold the same mailbox in its two forms, both are left unchanged and the migration log names
them by user id (`users.email: user X and user Y hold the same mailbox ...`): resolve each pair by hand.
Until then, SSO and SCIM pick neither account. An address whose domain is not valid IDNA is left as
it is and logged.

A domain written in Unicode that IDNA would change, such as one with full-width letters, invisible
characters or a trailing dot, is now refused when it comes in through SSO, SCIM, the admin user form
or an email change. SSO and SCIM also ignore only the case of ASCII letters when they match an
address, so a Unicode look-alike, such as the Kelvin sign in place of `k`, is a different address
(see [Single sign-on](single-sign-on/index.md)).

## Upgrading to 0.21.0

### The bundled nginx reads the proxy settings

The bundled nginx now reads `TRUSTED_PROXIES` and `TRUSTED_PROXY_HOPS` from `.env` too, to take the
client's address from `X-Forwarded-For` (see [Client addresses behind a proxy](configuration.md#client-addresses-behind-a-proxy)).
If your outer proxy is in front of nginx, list it in `TRUSTED_PROXIES` as well.
The `/health/` route now checks the client's address, so an uptime monitor that reaches it through an
outer proxy is refused with `403` unless its address is allowed (see the proxy settings above).

### ffprobe runs in a sandbox

`celery-media` now runs each ffprobe under `prlimit`, Landlock and seccomp, and hands it only the
recording it probes (see [Recording metadata](configuration.md#recording-metadata)). No action is
needed with the bundled `-media` image on Linux 5.13 or later with Landlock enabled. A
self-managed media worker needs ffprobe 6.0 or later, `prlimit` (util-linux) and libseccomp. After
the upgrade, `docker compose logs celery-media` should show "ffprobe runs sandboxed". If it says "ffprobe
cannot be sandboxed here", probes are refused (`sandbox_unavailable`) until the host is updated;
recordings still upload and play, and are probed again by the usual retries (up to five,
six hours apart).

### Re-uploaded files that crashed ffprobe stay download only (migration `0177`)

An upload with the same bytes as a recording whose probe crashed ffprobe, or that is kept download
only, is now download only from the start, in any project (see [Unreadable uploads are deleted](configuration.md#rejected-recordings)).
Migration `0177` adds a partial index on the content hash of meeting recordings, built
concurrently; no action is needed.

### Concurrent recording uploads are capped by Specivo, after sign-in

The instance-wide cap on recording uploads running at once moved from the bundled nginx into
Specivo: `MEETING_MEDIA_MAX_CONCURRENT_UPLOADS_TOTAL` (default 20, `0` turns it off) counts only
uploads that are authenticated and allowed, so requests without valid credentials can no longer
take every upload slot. One upload more gets `429` `media_uploads_busy` with `Retry-After: 30`.
The per-user cap, `MEETING_MEDIA_MAX_CONCURRENT_UPLOADS`, now counts an agent's uploads against
the person it acts for, as playback already did. The bundled nginx's instance-wide upload cap goes
from 20 to 200 and stays as a backstop. No action is needed; if you raised nginx's cap in a copy
of `nginx/default.conf`, set the new setting instead (see [Meeting recordings](configuration.md#meeting-recordings)).

### Calendar feeds: their own switch, and revoked with the account's credentials

`calendar_feeds_enabled` now changes only through `PATCH /api/v1/admin/settings/calendar-feeds/`
(`{"enabled": false}`) or the **Calendar feeds** card in **Administration**, **Settings**; every
change is audited. The generic `PATCH /api/v1/admin/settings/` refuses the key with 422
`setting_managed_elsewhere`: update scripts that set it there. The current value carries over.
Feeds are now also revoked by an administrator's password reset, a forced password change,
a reset through the "forgot password" email link, an email address change, expiring legacy
passwords, "sign out everywhere", deactivation and an identity provider's deprovisioning. An
administrator can revoke all feeds of one person, or sign a person out everywhere (every session
and feed, `POST /api/v1/admin/users/{id}/sign-out-everywhere/`; see
[Calendar feeds](configuration.md#calendar-feeds)). Feeds of accounts deactivated before the upgrade
answer 404 as before, and are revoked when such an account is reactivated. No action is needed.

### Session-only actions need a fresh sign-in

Actions reserved to a person in the browser now need the browser's own session. These are the
session-only administration actions (SSO settings, password resets, accounts created with a
password, unlocking and reactivating accounts, keys and Hermes receiver secrets for other users,
turning calendar feeds on, revoking a person's feeds), redacting, purging and undoing transcript
text, reading redacted text, confirming links as a person, creating or rotating your calendar
feeds, and connecting an SSO account or signing in again there to change your email. A login
token is refused there with 403 `api_key_not_allowed`, whether it is sent as
`Authorization: Bearer` or as the session cookie. Browser sessions from before the upgrade are
refused there too: sign in again once.

### Redactions list the issues that hold copied words (migration `0179`)

An issue created from meeting passages now records that it holds, or may hold, the passages' words,
and redacting a passage lists the issues that still hold them (see
[Issues and decisions that hold a copy of the words](../projects/meeting-review.md#issues-and-decisions-that-hold-a-copy-of-the-words)).
In a meeting with a redaction, new issues get the link to the passages, never the words. Earlier
versions did not record whether the quote was copied, so migration `0179` (new table
`passage_quote_copies`) marks every issue created from passages before the upgrade as "may hold the
words": every redaction of that meeting lists them. An issue whose link to the passages was removed
before the upgrade has no record and is not listed; if you redact such a meeting, check those issues
yourself. No action is needed otherwise.

### Redactions also list decisions and issues made from action items (migration `0180`)

A redaction now also lists the decisions whose source is a selection or a passage of the meeting,
and the issues made from the meeting's action items (see
[Issues and decisions that hold a copy of the words](../projects/meeting-review.md#issues-and-decisions-that-hold-a-copy-of-the-words)).
Migration `0180` adds `decision_id` to `passage_quote_copies` and records, as "may hold the words",
every existing decision with an excerpt of a meeting as its source and every issue made from an
action item. A decision whose passages were deleted before the upgrade
lost its excerpt and is not listed. In the REST response, `quote_copies` gets a `decisions` list and
every entry a `kind` (`issue` or `decision`); `hidden_count` counts both. No action is needed.

### Transcript import: two confirmations instead of `force`

The transcript import no longer takes `force`. Two flags confirm its two consequences, and neither
implies the other: `force_links` lets a replace remove the links, decisions and action items on the
current passages, and `force_redactions` lets an import into a transcript with redactions bring the
file's text back, hidden words included. This applies to the REST upload
(`POST /api/v1/projects/{key}/meetings/{n}/transcript/`, as form or JSON fields) and to the MCP
tool `specivo_import_transcript`. An import without a flag it needs answers `409`
`transcript_has_links` or `transcript_has_redactions`, or `transcript_needs_confirmation` when both
are missing; `details.confirmations` lists each `code` with the `flag` that confirms it. A REST
request that still sends `force` is refused with `422` (field `force`). The audit event
`meeting_transcript_imported` records `force_links` and `force_redactions` instead of `force`.
Update scripts and agents that send `force`; nothing else needs doing.

### Three avatar colours are a little darker (migration `0200`)

Initials on `#5B8C5A`, `#B85C4A` and `#6B7B8D` stayed below 4.5:1 contrast, so the default avatar
palette now has `#4F7D4E`, `#B65947` and `#5F6F80` instead. Migration `0200` replaces the old
values in the `avatar_color_palette` setting and in each person's chosen avatar colour; other
colours stay. No action is needed.

### Remembered speakers keep the label as first heard (migration `0201`)

A meeting series now stores each remembered speaker label as it was first written ("Team Lead"), next to
the lower-case form matching uses. Migration `0201` adds the column and fills it with the lower-case
label for the speakers remembered before the upgrade: their original case cannot be recovered. To show
one as written, forget it on the series page and map it again. Series answers (REST) gain
`hidden_topics`, the number of standing topics the caller cannot see. No action is needed.

### Speech jobs for meetings (migration `0205`)

Projects can send meeting recordings to a connected speech service for a transcript or a playback
copy (see [Transcribe or convert with the speech service](../projects/meetings.md#transcribe-or-convert-with-the-speech-service)).
Migration `0205` adds the table `speech_jobs` and the nullable column
`meetings.media_original_attachment_id`; existing meetings keep their recording. Every project starts
with the `speech` setting off, so nothing is sent until a project opts in. A connection in webhook
mode with a key without the `webhooks` scope is now saved and polls instead of being refused. No
action is needed.

### Importing into a transcript with redactions needs an administrator in the browser

An import into a meeting with redactions, whether it replaces the transcript or adds after it, now
needs an instance administrator signed in in a browser, as undoing a redaction does. An API key, an
agent or a login token gets `403` `transcript_redactions_forbidden` whatever the flags say, and the
refused attempt is recorded in the security audit log as `meeting_transcript_import_refused` (see
[Importing a transcript](../projects/meetings.md#importing-a-transcript)). A meeting stays redacted after a
replace or a purge until each redaction is undone. Scripts and agents that import into such meetings
need a person to do it instead; nothing else needs doing.

### Speech service connection, meeting proposals and undoing redactions (migrations `0178`, `0203`, `0204`)

Migration `0203` adds the empty table `speech_connection`; an instance without a speech service
behaves as before (see [Speech service connection](../integrations/speech-service.md)). Migration
`0204` adds the table `meeting_proposals` and four columns on `meetings` that record who wrote a
summary through an accepted proposal: agents propose a summary, decisions, action items and links,
and people accept them on the **Summary and outcomes** tab (see
[Reviewing proposals](../projects/meetings.md#reviewing-proposals)). Migration `0178` lets the
transcript history record an administrator's undo of a redaction. No action is needed.

## Upgrading to 0.20.0

After migration, the nightly link suggestion sweep builds keyword profiles for existing content in projects using keyword suggestions.

### Link suggestions across projects

The upgrade leaves cross-project suggestions off. After upgrading, enable the instance setting and
opt in both projects if you want to use them. See [Suggestions across projects](../wiki/history-linking.md#suggestions-across-projects).

### The media worker has its own image

Refresh `docker-compose.yml` from the 0.20.0 release before you pull and
restart. The API and general workers still use the image selected by
`SPECIVO_VERSION`. The `celery-media` service pulls the matching tag with
`-media` appended, for example `specivo/specivo:0.20.0-media`. Both tags are
published to Docker Hub and GHCR. The media image contains `ffprobe`.

If you maintain a custom Compose file, update the image for `celery-media`
and keep its media network, read-only mount and Valkey ACL settings. If you
mirror images, copy both tags to your registry. Set `SPECIVO_MEDIA_IMAGE` if
the media image has a different name or you want to pin its digest.

Rollback to a pre-0.20.0 version uses that version's Compose file. If you keep
the new Compose file, point `SPECIVO_MEDIA_IMAGE` to the old shared image,
for example `specivo/specivo:0.19.0`.

### MCP connections per client address

Take the new `nginx/default.conf` with the release. It adds `limit_conn_zone specivo_mcp` and
`limit_conn specivo_mcp 64` on `/mcp/`: one client address may hold at most 64 open MCP connections,
and nginx answers HTTP 429 past that. An agent holds one event stream plus one connection per tool
call running, so ordinary agents never reach it. If you replaced the file with your own, or another
proxy stands in front of Specivo, see
[Proxies in front of Specivo](configuration.md#proxies-in-front-of-specivo): behind a proxy that does
not pass the client's address on, every client shares one address and this one limit.

- **What to do:** take the new `nginx/default.conf` (or add the two lines to your own copy), then
  `docker compose restart nginx` so nginx reads it.

### `KILL_TOKEN` is gone (migration `0161`)

The emergency kill switch was never switched on: its API was not mounted, so `KILL_TOKEN` did
nothing. 0.20.0 removes the setting, the unused code and its two empty tables (`kill_events`,
`kill_trigger_configs`). To stop an agent, deactivate its account or revoke its API keys and
credentials, and switch its Hermes receivers off.

- **What to do:** delete the `KILL_TOKEN=` line from `.env` if you have one. A value left there is
  ignored, so it does not stop the upgrade.

### MCP tools: renamed parameters and shorter answers

Parameters that name an item now follow one scheme: `ref` for an item of any kind, `issue_ref` for an
issue, `other_ref` for the second end of a pairing. The old names are gone (no aliases):

| Tool | Old parameter | New parameter |
|---|---|---|
| `specivo_add_relation` | `issue_to_key` | `other_ref` |
| `specivo_metadata` | `target_ref` | `ref` |
| `specivo_tag` | `target_ref` | `ref` |
| `specivo_dismiss_finding` | `subject_ref` | `ref` |
| `specivo_decisions` | `target_ref` (link, unlink) | `other_ref` |
| `specivo_decisions` | `item_ref` (list filter) | `ref` |
| `specivo_link_passage` | `target_ref` | `other_ref` |

The REST API keeps its field names (`issue_to_key` on `POST /api/v1/issues/{key}/relations/`).

What the tools print changed too:

- `specivo_show_issue` and `specivo_read_wiki` no longer print `Lock version:` (no issue or wiki tool needs
  it from the agent). `Created:` and `Updated:` read `2026-12-20 17:25 Asia/Bangkok`: to the minute, in the
  key owner's time zone, named.
- Their `Links to:`, `Linked from:`, `Related:` and `Decisions:` lines list at most 8 items, titles cut
  at 60 characters, then `+N more: specivo_get_links`.
- `Possibly related (suggested, not linked):` lists up to 3 items without scores, and is left out with
  `metadata_only=true`. `specivo_get_links(ref, include_suggestions=true)` has the scores.
- Tool descriptions in `tools/list` no longer end with `Details: specivo_setup_guide(tool=...)`.
- `specivo_setup_guide()` is about 15 KB instead of 57 KB: concepts, toolsets and workflows. Per-tool
  detail is in each tool's full help (`specivo_setup_guide(tool="<name>")`).

- **What to do:** update agent skills, prompts and scripts that call these tools with the old names.
  A call with an old or unknown parameter name fails with the tool's parameter list, so an agent can
  correct it.

### External PostgreSQL 15 to 17 (migration `0163`)

External PostgreSQL 15–17 can start Specivo again. If you are upgrading directly from 0.18.0,
take a [backup](backup-restore.md) and stop the whole Specivo stack before starting the 0.20.0
image against your existing supported external database. The image applies the intervening
migrations. The [0.19.0 upgrade steps](#upgrade-steps-0190) describe the other preparation for
those migrations. For a direct upgrade to 0.20.0, the server can be PostgreSQL 15 or newer.

If you are moving a 0.19.0 database to PostgreSQL 15 or 16, upgrade Specivo to 0.20.0
on the original server before taking the dump. Migration `0163` replaces an AI usage
constraint whose original expression requires PostgreSQL 17 or newer. A downgrade
across that migration needs PostgreSQL 17 or newer.
The [database check](configuration.md#database-check) shows the server version, extension
checks, and the warning for majors outside continuous testing.

### Audit events get an event id (migration `0166`)

Every security audit row gets a stable `event_id` and a `schema_version`, for the new
[export feed](audit-log.md#export-feed). The migration fills the rows already there, so it
rewrites the whole audit log once, in one transaction: allow about a minute per million rows. The
audit log is locked until it ends (requests wait, so upgrade with the stack stopped as usual), and
it needs **free disk space about the size of the whole audit log with its indexes**, freed again
by autovacuum afterwards. Check the size before you upgrade:

```bash
docker compose exec db psql -U specivo -d specivo -c \
  "SELECT pg_size_pretty(sum(pg_total_relation_size(inhrelid))) FROM pg_inherits WHERE inhparent = 'security_audit_logs'::regclass"
```

If the disk is short, lower `AUDIT_LOG_RETENTION_MONTHS` and let the daily job drop old months
before upgrading, or add space.

### Maintenance runs record who started them (migration `0167`)

The search index rebuild, the link graph rebuild and the embedding backfill now record who asked
for the current run (`requested_by_id`, `run_options` in the
[job records](configuration.md#maintenance-jobs)), and asking for a reindex or a rebuild writes
`maintenance_run_requested` to the audit log. The audit log's own retention writes a row for each
month it drops and for repeated failures (see [Retention](audit-log.md#retention)). Runs from
before the upgrade name nobody. Nothing to do by hand.

### AI usage storage (migration `0168`)

Migration `0168` copies existing AI usage into monthly database partitions.
On installations with substantial usage history, allow time for the copy and
index builds. The migration holds exclusive locks on the usage table and the
tables that reference it. If it cannot acquire a lock within 30 seconds, it
names the table and you can retry in a quiet maintenance window. Allow disk
space for both copies and the database write-ahead log. A downgrade copies the
rows back into one table and takes the same locks.

### Replacing the embedding model (migration `0169`)

Embedding models now have a state (`building`, `active`, `retired`) and a fingerprint of their
files, and a new model can be built next to the current one and switched to in one step (see
[Changing the model](semantic-search.md#changing-the-model)). The migration makes the default model
`active` and any other registered model `retired` (with no retire date, so the automatic drop
leaves it alone; drop it yourself if you do not need it). The worker fills in the fingerprint of
the active model when it starts. The unused `project_embedding_configs` table is dropped.

- **Renamed:** deleting a model is now called a drop. Its status moved from
  `.../embedding-models/{id}/retire/status/` to `.../{id}/drop/status/`, the model list says
  `dropping` instead of `retiring`, the job is `embedding_model_drop`, and the audit events are
  `embedding_model_drop_requested`, `embedding_model_dropped`, `embedding_model_drop_failed`.
  `embedding_model_retired` now means a model was replaced; older rows keep their old meaning.
- **Removed:** `--reembed` of `backfill_embeddings` and `?reembed=true` of the background backfill.
  To use new model files, register them as a new model instead of writing them over the old ones;
  changed files under a registered model are refused (`embedding_model_files_changed`).
- **New setting:** `EMBEDDING_RETIRED_DROP_AFTER_DAYS` (default `7`).
- **What to do:** nothing for the upgrade itself. Scripts that call `retire/status/` or pass
  `reembed` need the new names.

### Search impressions (migration `0171`)

Searches by signed-in people and agents now keep the ids, ranks and scores of the results they
returned, for the offline comparison of embedding models (`make eval-search`); see
[Search impressions](../projects/index.md#search-impressions). The migration adds the empty
`search_impressions` table.

- **New settings:** `SEARCH_IMPRESSIONS_ENABLED` (default `true`) and
  `SEARCH_IMPRESSION_RETENTION_DAYS` (default `90`).
- **New project setting:** `search_impressions`. Public projects store impressions unless set to
  `false`; private projects store none until set to `true`.
- **What to do:** to collect impressions in a private project, a project manager sets
  `PATCH /api/v1/projects/{key}/ {"search_impressions": true}` while signed in. To store none at
  all, set `SEARCH_IMPRESSIONS_ENABLED=false`.

### Agent evidence trail (migration `0172`)

History entries, wiki versions and issues now record the agent session they were written in, so a
reader can open [what the agent searched and read before the write](../ai-agents/capabilities.md#how-this-was-written-the-evidence-trail).
The migration adds a nullable `agent_session_id` column to `journals`, `wiki_contents` and
`issues`, and `on_behalf_of_id` (the person an agent wrote the version for) to `wiki_contents`; it
rewrites no rows and takes a moment.

- **What to do:** nothing. Writes made before the upgrade have no trail. A trail reaches back as far
  as the shorter of `SEARCH_IMPRESSION_RETENTION_DAYS` and `AUDIT_LOG_RETENTION_MONTHS`.

### Link graph dates (migration `0174`)

Startup dates existing text links using the issue creation date, comment date,
or first recorded wiki page date. Date-window reads can then include links from
older imported or restored text. The source date is used for links in the
current text, and historical links which were removed remain absent.

Allow a maintenance window on instances with large link graphs: migration
`0174` rewrites every stored text link under an exclusive lock on the link
table, so link reads and writes wait until it ends (downtime). The duration and
write-ahead log space depend on the number of those links. If it cannot acquire
the lock within 30 seconds, it says so and you can retry in a quiet maintenance
window. A downgrade restores their original write dates and takes the same lock.

### Link suggestions record both projects (migration `0176`)

For [link suggestions across projects](#link-suggestions-across-projects), every stored suggestion
now records the project of each end. Migration `0176` adds the column, fills it with one `UPDATE` of
every row of `entity_suggestions`, makes it `NOT NULL`, adds its foreign key and builds its index
without `CONCURRENTLY`. The table is locked while it runs, so on an instance with many suggestions
allow some minutes and write-ahead log space; on a small one it takes a moment. A downgrade deletes
the cross-project suggestions and the instance setting that allows them.

- **What to do:** nothing besides the time. The nightly computation fills in suggestions as before.

## Upgrading to 0.19.0

Specivo 0.19.0 is built for large instances. It runs 23 migrations (`0138` to `0160`), puts time
limits on requests and background tasks, starts deleting two kinds of old rows, and changes a few
REST and MCP answers. Follow the steps below in order; the sections after them explain each change.

### Upgrade steps, in order {#upgrade-steps-0190}

**Before you start**, take a [backup](backup-restore.md), and check that your database runs
PostgreSQL 18 or newer: 0.19.0 refuses to start on an older server (see
[PostgreSQL 18 is the minimum](#postgresql-18-is-the-minimum-migration-0156)). The bundled `db`
service already runs PostgreSQL 19.

1. **Stop the whole stack before you start the new version.** The old and the new version lock
   comments, sub-task trees and agent sessions under different keys, so they must never run side by
   side. Stop everything, pin the new version and pull it:

    ```bash
    docker compose down
    # .env
    SPECIVO_VERSION=0.19.0
    docker compose pull
    ```

2. **Start it, and let migrations `0138` to `0160` run.** The `api` container runs them when it
   starts:

    ```bash
    docker compose up -d
    docker compose logs -f api
    ```

    Several migrations lock a table until the whole upgrade commits: the audit log, search, the
    link graph and AI usage wait meanwhile. Plan the upgrade for a quiet time; the sections below give
    the time per million rows. Migrations `0155` and `0156` wait at most 10 seconds for the audit
    log's lock. If a long transaction holds it, the migration stops with a message that says so, and
    the `api` does not start. An upgrade that stops in a concurrent index build is finished the same
    way. Once the transaction has ended, start the `api` again; it runs the migrations that are left:

    ```bash
    docker compose restart api
    ```

    Migration `0149` can also stop on AI usage entries changed by hand; it prints the fix (see
    [AI spend reads a daily summary](#ai-spend-reads-a-daily-summary-migration-0149)).

3. **Size the database settings.** The bundled PostgreSQL now starts with the `small` settings
   profile, which suits a host with 2 to 4 GB. On a larger host, choose a bigger one in `.env` and
   recreate the database container. If you tuned the bundled database with `ALTER SYSTEM` or a
   mounted `postgresql.conf`, set `DB_PROFILE=none` instead, or the profile overrides your values:

    ```bash
    # .env
    DB_PROFILE=medium        # small, medium, large or none
    DB_SHM_SIZE=1g           # 4g with large
    docker compose up -d db
    ```

    With your [own database](configuration.md#postgresql-profiles-external), add the `postgresql.conf`
    lines of the profile that fits the database host's memory, keep any larger values you already
    have, and restart PostgreSQL. Then check `max_connections`:

    ```bash
    docker compose exec db psql -U specivo specivo -c "SHOW max_connections"
    ```

    It must be above what Specivo opens: 30 for each `api` process (`DB_POOL_SIZE` 10 plus
    `DB_MAX_OVERFLOW` 20), plus 2 for each worker process, plus about 10 in reserve (see
    [Connection pool](configuration.md#connection-pool)). The `small` profile's 100 is enough for
    the bundled stack on a 4-core host.

4. **Vacuum the rewritten tables.** Migrations `0141`, `0142`, `0147` and `0153` rewrite rows of
   the search tables and the wiki history. Give the space back and refresh the planner statistics
   once:

    ```bash
    docker compose exec db psql -U specivo specivo \
      -c "VACUUM (ANALYZE) search_chunks" \
      -c "VACUUM (ANALYZE) chunk_embeddings" \
      -c "VACUUM (ANALYZE) wiki_contents"
    ```

5. **Decide what old rows to keep, before the first night.** Two new nightly jobs delete old rows:
   agent work activity older than 400 days (at 02:20 UTC) and the credential audit trail older
   than 24 months (at 02:25 UTC). To keep everything, set both to `0` before the first run:

    ```bash
    # .env
    AGENT_ACTIVITY_RETENTION_DAYS=0
    CREDENTIAL_AUDIT_RETENTION_MONTHS=0
    docker compose up -d
    ```

    See [Work activity is kept for 400 days](#work-activity-is-kept-for-400-days) and
    [The credential audit trail is kept for 24 months](#the-credential-audit-trail-is-kept-for-24-months-migration-0155).

6. **Update the ai-usage reporter** on every machine that sends usage. The server now refuses work
   activity older than its retention with the error `expired`; newer reporters settle such records
   instead of counting them as errors and sending them again. Install version 0.10.2 or later:

    ```bash
    uv tool install --force git+https://github.com/specivo/ai-usage-reporter@v0.10.2
    ```

7. **Fix scripts that page or read in bulk.** These REST and MCP answers change:
    - Issue lists refuse an `offset` above 1,000 (`422`). Scripts that page past it must pass the
      `next_cursor` of each answer as `cursor` (see
      [Issue lists at scale](#issue-lists-at-scale-migration-0151-api-changes)). Counts stop at
      1,000 and set `total_is_lower_bound`.
    - The audit log API reads the last 7 days unless you pass `after` or `all_time=true` (see
      [The audit log gets three indexes](#the-audit-log-gets-three-indexes-in-migration-0148-and-a-7-day-default-range)).
    - The wiki history list leaves out each version's `text` unless you pass `include_text=true`.
    - Deleting an embedding model answers `202`, not `204`.
    - A request past its time limit answers `503` with the code `statement_timeout`.
    - An MCP client past its number of running tool calls gets a busy error and should retry (see
      [MCP tool calls are limited](#mcp-tool-calls-are-limited)).

8. **Run `backfill_embeddings` in `celery-embeddings`.** The embedding model lives in that worker
   now, not in the `api`:

    ```bash
    make backfill-embeddings
    # or
    docker compose exec celery-embeddings python -m specivo.cli.backfill_embeddings
    ```

9. **Lower the `api` memory limit if you raised it.** The `api` no longer loads the embedding
   model and needs about 300 MB; a 1 GB limit leaves plenty of room. `celery-embeddings` keeps
   needing about 1 GB. See
   [Search queries are embedded by `celery-embeddings`](#search-queries-are-embedded-by-celery-embeddings-the-api-stays-small).

### Files and time entries record the person an agent worked for (migration `0138`)

A file an agent uploads, and time it logs, now record the person the agent worked for at the time.
Such a file or entry counts as that person's own only, not as the own file of whoever the agent works
for later: after you move an agent to another person, the new person needs their general rights to
change the old person's files and entries. Migration `0138` adds the column and fills it for older
files from the issue history (upload entries and comments written on behalf of a person); files the
history does not cover count as nobody's own. Older time entries are not filled in.

Time logged by a commit command (`ACME-12 @2h`) is now stored with the source `commit` instead of
`manual`, and a person's entry shows a **Commit** badge (see
[Log time from a commit](../projects/time-tracking.md#log-time-from-a-commit)). Entries logged
before the upgrade stay `manual`. You don't need to run anything. Migration `0150` adds a small
index for credential validation and needs nothing either.

### Agents read only what their person may see

An agent that [works for a person](../ai-agents/api-keys.md#what-the-agent-can-read) now reads only
what both of them may see: issues, wiki pages, search hits, time and AI usage entries, excerpts and
user names. An issue the person cannot see answers `404` to the agent, as if it did not exist,
where it used to answer an audited `403`. An agent whose person is deactivated reads nothing. The
statuses offered to such an agent are only those the person's workflow allows.

After the upgrade, open each agent's account under **Administration → Users**. If it is assigned to
issues its person cannot see, a warning lists them, with a button that unassigns the agent from
them. An administrator agent can no longer approve, reject or mark paid the AI reimbursement claim
of the person it works for.

### Switching off issue tracking hides issues from everyone

With the **Issue tracking** module off, a project's issues are hidden from everyone,
administrators included, as the wiki and meetings already were (see
[Modules](../projects/index.md#modules)). Its issue pages answer `404`, REST and MCP lists and
search return nothing, and creating an issue is refused. The files of a wiki page also follow the
wiki module and the page trash, for administrators too. Nothing is deleted: switching a module back
on shows everything again.

### MCP tool calls are limited

An API key can run 16 MCP tool calls at once, a person 24 over all their keys, and each `api`
process 64. A call past a limit fails at once with **The server is busy with too many tool calls;
retry in a moment**. The audit rows of a tool call are written shortly after it answered (about a
tenth of a second), not before. Under heavy load or while the database is down, some audit rows can
be dropped; each drop is logged as a warning with the event types and their number. There is
nothing to set.

### The audit log is locked while migration `0139` runs

Migration `0139` builds an index on the security audit log (for the audit throttle's background
task) and fills in who rejected each rejected concept mention, from the audit log. The index is
built with a plain `CREATE INDEX`, which blocks writes to the audit log until it finishes, and the
fill reads the audit log once. On a large log this takes minutes; requests that write an audit row
wait meanwhile. Plan the upgrade for a quiet time. You don't need to run anything: the migration
runs when the `api` container starts.

### Recurring patterns keep the person an agent saved them for

Migration `0140` drops the foreign keys (and their indexes) from the two columns that record the
person an agent worked for when it saved a recurring pattern, so deleting that person no longer
restarts a stopped series. It also moves the skip reasons recorded for the agent that saved someone
else's pattern last to the new `last_writer_*` codes where that can be told (patterns a person
authored). You don't need to run anything. A series that already resumed because its person was
deleted before the upgrade can't be found by the migration; if you deleted such a person, check the
patterns their agents saved and take them over or disable them.

Don't downgrade below `0140` once you have deleted a person whose agent saved recurring patterns:
the downgrade clears the deleted person's id, and the series stopped for them resume as an
autonomous agent's.

### Search is locked while migrations `0141` and `0142` run

Keyword search now uses its full-text indexes for every query. For that, two migrations rewrite
search data once:

- `0141` copies each search chunk's project and type onto the chunk (`search_chunks`). It drops
  the chunk full-text index, updates every chunk in batches, and builds the index again.
- `0142` marks the current version of each wiki page (`wiki_contents.is_current`) and replaces the
  full-text index over all wiki versions with one over current versions only.

Each takes an exclusive lock on its table. All pending migrations run in one transaction, so both
locks are held until the whole upgrade commits, not only while `0141` and `0142` run: search,
indexing of new content, and reading or saving wiki pages wait until then. Plan for about one to
two minutes per million search chunks and about a minute per million wiki versions. You don't need
to run anything: the migrations run when the `api` container starts. After the upgrade, vacuum the
rewritten tables ([step 4](#upgrade-steps-0190)).

After a large wiki import (thousands of pages with their history), run
`docker compose exec db psql -U specivo specivo -c "VACUUM (ANALYZE) wiki_contents"` once it has
finished: each imported version is written twice (inserted, then marked as the current one), and
the vacuum gives the space back and refreshes the statistics wiki search is planned with.

Keyword search counts now stop at 1,000 matches per kind and show **1000+** beyond that (see
[Semantic search](semantic-search.md#keyword-semantic-and-hybrid)). REST clients read the new
`total_is_lower_bound` field of `GET /api/v1/search/`.

### The link graph is locked while migration `0143` runs

Migration `0143` replaces two indexes of the stored text links (`entity_links`) with ones that
also hold the link's id, so the link graph of an item with thousands of links reads only the
links it shows. It builds the new indexes first, which blocks writes to the links, and then drops
the old ones, which takes an exclusive lock that blocks reads too. All pending migrations run in
one transaction, so the lock is held until the whole upgrade commits: link graphs, backlinks and
the background task that updates the links of an edited issue, comment or wiki page wait until
then. Plan for about a minute per ten million links. You don't need to run anything: the
migration runs when the `api` container starts.

### Maintenance jobs resume, and the link rebuild skips unchanged texts

Migration `0144` adds two empty tables: `maintenance_jobs`, where the search index rebuild, the link
graph rebuild and the embedding backfill record their progress, and `link_source_digests`, where the
link graph rebuild remembers what each text looked like when its links were built (and whether it
named a key or page that did not exist yet). The migration takes moments and needs nothing from
you.

These jobs now commit in small batches and resume where they stopped when started again; see
[Long-running maintenance jobs](configuration.md#maintenance-jobs). The first full link graph
rebuild after the upgrade still reads and rebuilds every text, because no digests exist yet; the
ones after it skip the texts that did not change. Scripts that start a job through the REST API
keep working; the new `restart` (and, for the link rebuild, `force`) parameters are optional. The
embedding backfill endpoint now answers `409` while a backfill of the same model runs.

### New indexes for the dashboard activity and issue autocomplete

Migration `0145` indexes journals by time (`ix_journals_created_at_id`), so the dashboard activity
reads the newest entries instead of every entry you can reach. Migration `0146` adds a trigram index
on issue subjects (`ix_issues_subject_trgm`) for issue autocomplete, which now matches subjects from
three characters on (see [Picking an issue by key or subject](../issues/finding.md#picking-an-issue-by-key-or-subject)).

Each index blocks writes to its table (`journals`, `issues`) while it is built, and all pending
migrations run in one transaction, so writes wait until the whole upgrade commits. On a test
instance with 2 million journals and 200,000 issues each index took about a third of a second; plan
for a few minutes per hundred million journals and up to a minute per million issues with long
subjects (more on slow disks or with a small `maintenance_work_mem`). On a large instance you can
build both indexes beforehand without blocking writes; the migrations then find them and skip them:

```bash
docker compose exec db psql -U specivo specivo \
  -c "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_journals_created_at_id ON journals (created_at DESC, id DESC)" \
  -c "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_issues_subject_trgm ON issues USING gin (subject gin_trgm_ops)"
```

If a concurrent build fails, it leaves an invalid index behind: drop it
(`DROP INDEX CONCURRENTLY ix_issues_subject_trgm`) and run the command again. Otherwise you don't
need to run anything: the migrations run when the `api` container starts.

### Semantic search is locked while migration `0147` runs

Semantic and hybrid search now read candidates only from the projects the reader can see (see
[Vector index](semantic-search.md#vector-index)). For that, migration `0147` copies each chunk's
project onto its embeddings (`chunk_embeddings.project_id`, kept up to date by triggers from then
on) and indexes it. It rewrites every embedding row: per model it drops the HNSW vector index,
copies the project in batches, and builds the index again, which is far quicker than updating the
rows under the index.

The migration takes an exclusive lock on the embeddings, and locks the search chunks against
writes so no chunk changes project while its embeddings are copied. All pending migrations run in
one transaction, so the locks are held until the whole upgrade commits: semantic and hybrid search,
the indexing of new content and its embedding wait until then. The time is mostly the index build: on a test
instance with 300,000 embeddings (384 numbers each) the copy took under 2 seconds and the
index build about 4 minutes.
Plan for about as long as the first backfill of your model took to build its index, plus well
under a minute per million embeddings for the copy. Instances without an embedding model, or with
few embeddings, finish in seconds. You don't need to run anything: the migration runs when the `api`
container starts. After the upgrade, vacuum the rewritten tables ([step 4](#upgrade-steps-0190)).

From then on, moving an issue or a wiki page to another project also updates the project on its
embeddings, in one statement. Each updated embedding is inserted into the HNSW index again, so moving
many items at once (a bulk move of thousands of issues) costs about as much index work as embedding
them did.

### Semantic totals, model deletion and vector index builds

- **Totals.** A semantic or hybrid search no longer compares the query with every embedding to count
  its matches. The total comes from the index reads that found the results, so on a large instance
  it can be a lower bound, shown as `120+` (see
  [The total of a semantic search](semantic-search.md#the-total-of-a-semantic-search)).
- **Selective filters** (a status few issues have, a tag, comments only) are ranked exactly over the
  chunks they leave, so they find their true nearest matches and an exact total on any instance size.
- **Deleting a model** (`DELETE /api/v1/admin/embedding-models/{id}/`) now answers `202` and retires
  the model in a worker task, without locking the embeddings table; follow it at
  `.../embedding-models/{id}/retire/status/`. Scripts that expected `204` need the new status code.
  Saving content can take up to 3 seconds longer while a detach finishes (see
  [Changing the model](semantic-search.md#changing-the-model)).
- **Audit log**: retire requests, their outcome and background backfill starts are recorded
  (`embedding_model_retire_requested`, `embedding_model_retired`, `embedding_model_retire_failed`,
  `embedding_backfill_started`, under Administration).
- **New settings**: `VECTOR_INDEX_BUILD_MEMORY` (default `256MB`) and
  `VECTOR_INDEX_BUILD_PARALLEL_WORKERS` (default `0`) for a model's index build, the same values as
  before. See [Building the index](semantic-search.md#building-the-index).
- **Compose change**: the `db` service gets `shm_size: ${DB_SHM_SIZE:-1g}`, so parallel index builds
  have shared memory. It takes effect when the `db` container is recreated, which the
  `docker compose down` of [step 1](#upgrade-steps-0190) does.
- A daily worker task (`analyze-vector-tables`, 04:00 UTC) keeps the planner statistics of the
  embeddings tables; the first start analyzes them once if they have none.

### The audit log gets three indexes in migration `0148`, and a 7-day default range

Migration `0148` adds three indexes to the security audit log:

- by time (`ix_security_audit_created_at_id`, newest first), so the audit log page and
  `GET /api/v1/admin/audit-logs/` read one page instead of sorting every row of the range;
- by the login an admin action names (`ix_security_audit_target_login`) and by the login a failed
  sign-in named (`ix_security_audit_login_hint`), so filtering by a login no account has any more
  no longer reads the whole log.

Each index is built partition by partition with `CREATE INDEX CONCURRENTLY`, so audit writes, and
the requests that make them, go on during the build. The build waits for transactions that are
already running when it starts. On a test instance with 3 million audit rows the indexes took about
2 seconds; plan for a few seconds per million rows on slow disks or with a small
`maintenance_work_mem`. If the upgrade is interrupted, start it again: it drops a half-built index
and builds the rest. You don't need to run anything: the migration runs when the `api` container
starts.

Also in this release:

- The audit log page reads the **last 7 days** when no From date is given (it was 30 days); the page
  fills in the From date.
- The API (`GET /api/v1/admin/audit-logs/`) reads the last 7 days when no `after` is given; it read
  everything before. Queries with `user_id`, `login` or `ip_address` still read the whole history,
  and `all_time=true` does so for any query. The response returns the range it read in `after`
  (`null` when unbounded) and `before`. Scripts that read the whole log must pass `all_time=true`
  or an early `after`.
- Counts stop at 1,000. Past that the page shows `1000+`, and the API returns
  `total_is_lower_bound: true` with a `total_count` that is a lower bound (one row past what was
  counted, so `offset < total_count` loops keep paging). Page with the new `has_more` field.
- The daily retention job detaches old months on its own connection, each statement in its own
  transaction, and waits at most one second for its lock (it waited up to five seconds and held the
  lock until the whole job finished). It also drops months a stopped run left detached, and logs a
  month it cannot drop as an error. See [Retention](audit-log.md#retention).

### AI spend reads a daily summary (migration `0149`)

The hourly budget check and the AI spend reports no longer add up every usage entry of the period.
Migration `0149` adds `ai_usage_daily`, the counted (not excluded) usage summed per day and per
person, project, tool, provider, model, cost type, plan, payer, billing account, route, run kind,
profile and currency. Triggers on `ai_usage_entries` record every write as a change in a second
table, `ai_usage_daily_delta`, in the same transaction: usage sent by the reporter, the REST API,
MCP and imports, edits, excluding and including, moving to another person or project, deleting,
cost recomputation, and the deletion of a project, plan or billing account. Writers only add rows
there, so concurrent ingests and a running cost recomputation never wait for each other.

A new Celery beat job, `compact-ai-usage-rollup`, folds those changes into `ai_usage_daily` every
minute. Reports and the budget check read the summary and the changes not yet folded together, so
they are exact as soon as a write commits; the job only keeps the change table short. If
`celery-beat` is stopped for a long time, reports stay correct but slow down as the change table
grows; `make ai-usage-rollup ARGS='--compact'` folds it by hand. Reports grouped or filtered by
issue, branch, release or sprint, the agent hours and wall clock, and reports of people who see
only part of the usage still read the entries (see
[Large instances](../projects/ai-spend-reports.md#large-instances)).

The migration also adds a check that each usage entry's `long_context` holds whole token counts,
which is all Specivo has ever written there. Before adding it, the migration looks for entries
that would fail it; if there are any (an entry changed by hand), it stops with their ids and an
`UPDATE ... SET long_context = NULL WHERE id IN (...)` you can run, and changes nothing. Fix or
clear those entries and start the upgrade again.

The migration locks the AI usage entries for its whole run: **reads and writes of AI usage**
(reports, the budget check, the usage lists, ingest) wait until the upgrade commits. Before it
starts, it waits for open transactions that use the entries, so a long one (a cost recomputation
of a large range, a long import) delays the upgrade until it ends. All pending migrations run in
one transaction, so the wait lasts until the whole upgrade commits. It takes seconds per million
entries: on a test instance with 3 million entries the whole migration (the check and the fill)
took about 20 seconds; plan for about a minute per 10 million entries, more on slow disks. You
don't need to run anything: the migration runs when the `api` container starts, and the beat job
starts with `celery-beat`.

The admin dashboard shows an **AI usage summary** card with the changes waiting to be folded in,
and warns when the oldest has waited more than 15 minutes (`celery-beat` or the worker is not
running, or the compaction fails; its errors are in the worker log). The hourly budget check also
folds them before it reads.

To check the summary against the entries at any time, and to rebuild it if they differ (always
after restoring a **data-only** dump; see
[Backup & restore](backup-restore.md#ai-usage-summary-after-restore)):

```bash
make ai-usage-rollup                    # check; lists a few keys that differ
make ai-usage-rollup ARGS='--compact'   # fold the pending changes now (what the beat job does)
make ai-usage-rollup ARGS='--rebuild'   # rebuild from the entries (blocks usage writes meanwhile)
```

While a rebuild runs, usage writes and the reports that read the summary wait for it. The rebuild waits up to 30 seconds for transactions that are writing usage to finish; if they are
still open it stops without changing anything and says so (exit status 2). Run it again later.

### System sharing for versions

Only instance administrators can start sharing a version at **System** scope. Existing versions
keep their sharing scope. Project version managers can still edit them or narrow their scope.

### Issue lists at scale (migration `0151`, API changes)

Migration `0151` adds three small partial indexes on `issues` for the timeline and the calendar
(`ix_issues_project_start_date`, `ix_issues_project_due_date`, `ix_issues_project_dated_status`).
They are built with `CREATE INDEX CONCURRENTLY`, so issues can be created and edited during the
build; with 600,000 issues the three take about a second. If the upgrade is interrupted during a
build, run `docker compose restart api`: an invalid index left behind is dropped and built again.

Breaking changes in `GET /api/v1/projects/{key}/issues/`:

- Counting stops one issue past 1,000 matches, or one past the end of the requested page when
  that lies further (`offset` + `limit`). A new field `total_is_lower_bound` is `true` when it
  stopped: more issues match than `total_count` says.
- `offset` above 1,000 is refused (`422`, field `offset`). Page with the new `cursor` parameter:
  pass the `next_cursor` of the previous answer, with the same filters and `sort`. The last page
  has `"next_cursor": null`. See [Paging through the REST API](../issues/finding.md#paging-through-the-rest-api).
- A script that pages with `offset` until it reaches `total_count` must switch to `next_cursor`.

The MCP tool `specivo_list_issues` changes the same way: the header's total reads `1000+` past
1,000, `offset` stops at 1,000, and the last line `Next page: cursor=...` gives the cursor for the
next call. Hour totals are added up only for listings of up to 5,000 issues; a larger listing
says it was not summed.

Metadata filters (`key=value`) now use the metadata index; what they match is unchanged.

### Sub-task trees are repaired (migration `0152`)

Moving a sub-task to the top level could take sub-tasks after it, under the same parent, into the
moved issue's new tree. They kept their parent, but lists of sub-tasks and parents no longer showed
them in the right place. Migration `0152` checks every tree and rebuilds the ones that are wrong
from the parent links. The order of sub-tasks is kept where it can be recovered; a sub-task that was
taken along can end up elsewhere among its siblings when the old order is lost. The repair does not
change when an issue was last updated. The check takes about a quarter of a second for 200,000
issues; you don't need to run anything.

To check the trees later, for example after restoring a backup, run `make issue-trees`; add
`ARGS='--fix'` to repair what it reports. Issue edits wait while the repair runs. Issues whose
parent links form a loop are listed and left alone: give one of them another parent and run it
again.

Adding or moving a sub-task also no longer marks the other issues of its tree as updated: the
issues renumbered around it, parents included, keep their `updated_at` (a parent still gets a new
one when its dates or progress change with the sub-task). A client that syncs `lft`, `rgt` or
`root_id` by `updated_after` misses those changes from now on; resync those fields once in full.
Two sub-tasks created at the same moment in one tree no longer end up in each other's place.

### Edits re-embed only changed chunks (migration `0153`, API change)

An edit of an issue, comment, wiki page or attachment now rewrites only the search chunks whose
text changed, instead of all of them. Unchanged chunks keep their embeddings, so a wiki edit no
longer embeds the whole page again or leaves dead rows in the vector index.

Migration `0153` adds a `content_hash` column to `search_chunks` (no table rewrite, no backfill:
existing chunks get their hash when their source is next edited) and makes the unique index on
`(source_id, chunk_index)` deferrable. The new index is built with `CREATE INDEX CONCURRENTLY`
(a few seconds per million chunks), so search and saving go on during the build; only the short
swap at the end waits for running searches. If the upgrade is interrupted during the build, run
`docker compose restart api`: an invalid index left behind is dropped and built again. You don't
need to run anything.

Earlier wiki edits left dead rows in the vector index. The vacuum of [step 4](#upgrade-steps-0190)
marks their space reusable for new rows (it does not shrink the files).

Breaking change in `GET /api/v1/projects/{key}/wiki/{slug}/versions/`: the history list no longer
includes each version's `text` (it is `null`). Pass `include_text=true` to get it, or read one
version from `.../versions/{version}/`, which still returns its text.

### Fewer indexes on the busiest tables (migration `0154`)

Migration `0154` drops indexes that writes paid for and no read needed, on the tables written most:
AI usage entries, links, agent work activity, comments and history (`journals`) and issues. Each
one indexed a column whose parent row is never deleted (a user, a currency, an AI tool, a billing
account) and that no page or report needs an index for. Users are deactivated, never deleted, so
their columns need no index for that. Indexes that deleting an API key, a subscription, a price, an
attachment, a version or a project needs are kept, and so are the issue indexes lists read by
(tracker, priority, author, and the person an agent created the issue for). Four indexes become partial (only the
rows that have a value) and five are added: AI usage entries by subscription and day (replacing the
subscription index), three on `recurring_patterns` for deleted versions, sprints and categories, and
the work activity's day for the purge below. `ix_tags_project_id` goes (the unique tag name index
covers it). The migration's docstring lists every index with its reason.

Everything is built and dropped with `CONCURRENTLY`, so Specivo keeps working during the upgrade.
Each drop waits for the transactions running on its table; each build reads its table twice. If the
upgrade is interrupted, run `docker compose restart api`. Its downgrade builds the dropped indexes
again. The old and new versions lock comments and agent sessions under different keys, which is why
[step 1](#upgrade-steps-0190) stops the whole stack first.

### Work activity is kept for 400 days

The [work activity](../ai-agents/reporting-ai-usage.md#work-activity) the ai-usage reporter sends
(files, lines, tests and the timeline of each agent thread) is now deleted once it is 400 days old,
by its UTC day, once a day. The first run after the upgrade deletes everything older, in batches,
over as many nights as it takes. Usage entries, costs and measured time are kept, and so are agent
sessions. When an older session is next rebuilt (for example because one of its usage entries is
moved), it is built from its usage entries alone: its subagent rows go, and its page no longer shows
that work. Each purge that deletes rows writes an `agent_activity_purged` row to the
[security audit log](audit-log.md#ai-usage).
The ingest already refused activity older than 400 days, so a reporter that sends old records again
cannot bring them back.

To keep everything, set `AGENT_ACTIVITY_RETENTION_DAYS=0` before the upgrade's first night
([step 5](#upgrade-steps-0190)). A shorter period also works (30 days at least; Specivo refuses to
start with 1 to 29); the ingest then answers records older than it with `expired`. See [Configuration](configuration.md).

The outgoing webhook delivery log also keeps up now at any volume: the hourly clean-up deletes old
deliveries until none is left or a minute has passed, instead of at most 50,000 per run.

### Requests and background tasks have time limits; the bundled PostgreSQL gets a settings profile

Three new defaults can change how an install behaves:

- **Every database statement of a request has a time limit.** Reads (pages, `GET` API calls,
  read-only MCP tools, live updates) stop after **10 seconds**, writes after **30 seconds**,
  reports, admin exports, project deletes and bulk issue deletes after **120 seconds**, the health
  check after 3 seconds. Until now only visitors without
  an account had one (2 seconds, unchanged). A request past its limit answers `503` with the code
  `statement_timeout` (a page in the browser, a tool error over MCP) and is logged as a warning
  with its route; a write that is cut off is rolled back whole. If a page that used to load
  slowly now stops with this error, raise the limit in `.env` (for example
  `DB_STATEMENT_TIMEOUT_READ_SECONDS=30`, or `0` to leave it to the database's own setting) and
  run `docker compose up -d`, and look
  at the database's memory settings below. See
  [Request time limits](configuration.md#statement-timeouts).
- **Every background task has a time limit**: 30 minutes for indexing, 6 hours for backfills and
  rebuilds, less for mail, reports and clean-ups. A maintenance job that reaches it stops after
  its current batch, is recorded as failed where it stopped, and resumes on its retry or next run. See
  [Background task time limits](configuration.md#task-time-limits).
- **The bundled PostgreSQL starts with the `small` settings profile** instead of the image's
  defaults: `shared_buffers` 256MB (was 128MB), `work_mem` 8MB (was 4MB),
  `maintenance_work_mem` 128MB (was 64MB), `max_connections` 100 (unchanged), SSD cost settings
  and earlier autovacuum. It is safe on a 2 GB host. On a larger host choose `DB_PROFILE=medium`
  or `large` in `.env`; `DB_PROFILE=none` keeps the image's own settings as before. See
  [PostgreSQL settings profiles](configuration.md#postgresql-profiles).

  **If you tuned the bundled database with `ALTER SYSTEM` or a mounted `postgresql.conf`,** the
  profile now overrides every setting it names, because it passes them on the command line. Set
  `DB_PROFILE=none` in `.env` to keep your own settings, or move them to `command:` in
  `docker-compose.override.yml`. The database logs a warning at start when `postgresql.auto.conf`
  holds settings and a profile is on: `docker compose logs db | grep auto.conf`.

With your own database, nothing changes on the server: apply the profile's `postgresql.conf` lines
yourself if they suit it ([With your own database](configuration.md#postgresql-profiles-external)).
The pool of the `api` is now set with `DB_POOL_SIZE` and `DB_MAX_OVERFLOW` (the defaults, 10 and
20, are the old fixed values); see [Connection pool](configuration.md#connection-pool).

### Agent session pages read the issues of each step from a column (migration `0155`)

Migration `0155` adds `issue_ids` to the security audit log: the issues each row names (issue keys
in its details, old keys of moved issues, issue ids, and the issue the row is about). A trigger
fills it on every new row. A small index of the rows still without it is built `CONCURRENTLY` on
each monthly partition, so Specivo keeps working during the upgrade. Adding the column waits at most
10 seconds for the audit table's lock; if a long transaction holds it, the migration stops with a
message saying so: run `docker compose restart api` once it has ended. The agent session pages, their REST events and an
issue's **Agents** tab now read it, instead of searching every row's details on each request.

Rows written before the upgrade are filled by a background job, `audit_issue_ids`. Nobody starts
it: the workers start it themselves, newest month first, in short slices, and it resumes where it
stopped after a restart. It finishes only after a whole pass over the log finds no row left to
fill. Any row without the column, before or after the job finishes, is read the old way, so no page
changes while it runs. See its progress under `GET /api/v1/admin/maintenance-jobs/?job=audit_issue_ids`.
On a new install there is nothing to fill and the job is marked done by the migration.

One difference from the old way: a row is matched by the issue keys that existed when it was
written. A key that named no issue then (a typo, or an issue created later with that key) is not
matched afterwards.

### The credential audit trail is kept for 24 months (migration `0155`)

The credential broker's trail (`credential_audit_logs`: each short-lived credential issued to an
agent for an external system, and each revocation) used to grow without end. Migration `0155`
indexes it by time (built `CONCURRENTLY`), and a daily job now deletes rows older than
`CREDENTIAL_AUDIT_RETENTION_MONTHS`, **24 months** by default, counted in whole UTC months like the
audit log. The first run after the upgrade deletes everything older, in batches. Each run that
deletes rows writes a `credential_audit_purged` row to the [security audit log](audit-log.md#credential-audit-trail).

To keep everything, set `CREDENTIAL_AUDIT_RETENTION_MONTHS=0` before the upgrade's first night
([step 5](#upgrade-steps-0190)). See [Configuration](configuration.md).

### Suggested links stay fast in large projects

Suggested links compare each item with the others of its kind in its project. Above 20,000 issues
(or wiki pages) in a project, they now search the semantic index (HNSW) instead of comparing every
pair, so a full rebuild of a large project takes a fraction of the time. Such a project is
ranked 2,000 items at a time, each batch committed and limited to 10 minutes, and a rebuild
that reaches the background task's time limit goes on in a new task where it stopped. The
results are the same apart from ties. Smaller projects keep the exact comparison. Nothing to do.

### PostgreSQL 18 is the minimum (migration `0156`)

Specivo 0.19.0 needs PostgreSQL 18 or newer and refuses to start on an older server. Reads of a
stretch of the audit log use skip scans of its B-tree indexes, which PostgreSQL 18 added, so
migration `0156` drops the audit log's BRIN index on `created_at`. The drop takes a short exclusive
lock on the audit log and waits at most 10 seconds for it; if it gives up, run the upgrade again.
The bundled `db` service already runs PostgreSQL 19. With an external database below 18,
[upgrade the server](configuration.md#upgrading-an-external-database) before you upgrade Specivo.

### Transcript history stays in one month (migrations `0157` to `0159`)

Transcripts are stored in month partitions. A redaction now keeps its own rows and the history rows
it hides in the month of its passage (for a passage that is gone, the newest month among the rows
it hides), so a month can always be split out of the default partition and dropped whole, and
dropping an older month never takes the redaction of a passage that stays. Migration `0157` moves
the rows an older version stored in another month (a meeting that ran over the end of a month,
split, then redacted). A moved history row gets a new id: the `id` of a revision in the API can
change when a redaction hides it. Audit events written before keep the old ids. If a month still
points into another, `/health/` reports `"partitions": "blocked"` and the dashboard's Conversation
storage section names the month. Such a month stays in the default partition and is never dropped.
The health status reads what the daily partition task found (it shows `unknown` until the worker
has run once after the upgrade).

Rescheduling a meeting now moves the times of its transcript's passages too. Migration `0159` sets
the times of meetings rescheduled before the upgrade (passages with a time offset; others keep theirs). Each passage stays in the partition of the
month it was stored in: when a month is dropped, a rescheduled meeting's rows go with the month
they were stored in, not with the meeting's new date.

Migration `0158` adds indexes on the columns that name users, API keys, agent sessions and
external participants in transcripts, so deleting one of them no longer scans the transcript
history. It builds them while Specivo keeps writing (`CREATE INDEX CONCURRENTLY`, one partition at a
time); on a large instance it takes a few minutes. The upgrade needs nothing from you.

### Search queries are embedded by `celery-embeddings`; the `api` stays small

The `api` no longer loads the embedding model. Until now each `api` process loaded it on its first
hybrid or semantic search after a start, which took the container from about 300 MB to about
1 GB, and a container with a 1 GB memory limit was stopped by the kernel on that search. Now the
`celery-embeddings` worker, which holds the model for indexing anyway, also embeds search queries
and sends the vectors back through Valkey. Results are the same: the same model and the same
`query: ` prefix as before, and the query cache still answers repeated queries.

**The bundled compose file needs no change**, and no `.env` change: `celery-embeddings` already
runs, and `SEARCH_QUERY_EMBEDDER=worker` is the default. After the upgrade:

- The `api` container needs about 300 MB. If you raised its memory limit for the model, you can
  lower it again (1 GB leaves plenty of room). `celery-embeddings` keeps needing about 1 GB.
- While `celery-embeddings` is stopped, or for the few seconds it loads the model after a start,
  hybrid search returns keyword matches, and the `api` log says that the embeddings worker did not
  answer. Searches wait at most `SEARCH_QUERY_EMBEDDING_TIMEOUT_SECONDS` (default 3) for it.
- **A compose file of your own without `celery-embeddings`:** with `EMBEDDING_QUEUE=celery`, the
  general `celery-worker` answers the queries, and each of its processes loads the model on its
  first query (budget a copy of the model per process). With no Celery worker at all, set
  `SEARCH_QUERY_EMBEDDER=local` in `.env` to embed in the `api` as before.
- Requests and replies are encrypted with a key derived from `SECRET_KEY`, so the `api` and
  `celery-embeddings` need the same `SECRET_KEY`; the bundled compose file already gives both the
  one in `.env`. With your own Valkey, see [Where search queries are embedded](configuration.md#query-embedding).
- `make backfill-embeddings` now runs in `celery-embeddings`, where the model is, not in `api`
  (with `EMBEDDING_QUEUE=celery`: `make backfill-embeddings EMBED_SERVICE=celery-worker`). The
  command for it is `docker compose exec celery-embeddings python -m specivo.cli.backfill_embeddings`.
- The MCP search tools now have a budget per user: `SEARCH_RATE_LIMIT_PER_MINUTE` searches a minute
  (default 60), like signed-in searches on the page and the REST API. `specivo_search` and
  `specivo_who_knows` with a `query` share it. Past it the tool answers `rate_limit_exceeded` with
  the seconds to wait.

See [Where search queries are embedded](configuration.md#query-embedding).

### Attachment clean-up

A new nightly job (02:40 UTC) removes attachment rows whose issue, page, comment or meeting is gone,
then sweeps files in the attachments directory, over a day old, that no row points at. Its first run
after the upgrade also takes what earlier versions left behind, such as the files of deleted
projects. Back up the attachments directory before then.

The sweep does not delete files at once: it moves them to `.sweep-trash/<YYYY-MM-DD>/` inside the
attachments directory and deletes a day folder after 14 days (`ATTACHMENT_SWEEP_TRASH_DAYS`); in
`dry_run` or `off` the trash is never purged. To undo a night, fix the database first (or set
`ATTACHMENT_FILE_SWEEP=off`), then link the files back, for example
`docker compose exec celery-worker sh -c 'cd data/attachments && cp -al -n .sweep-trash/2026-12-20/. . && rm -r .sweep-trash/2026-12-20'`
(if you changed `ATTACHMENT_UPLOAD_DIR`, `cd` there instead). See
[Attachment sweep trash](configuration.md#attachment-sweep-trash).

To see first what it would take, set `ATTACHMENT_FILE_SWEEP=dry_run` in `.env` and restart
`celery-worker`. The worker log then lists each file with its size and modification time, and no file
is moved; orphan rows are still removed, but their files stay. Set it back to `delete` (the default)
when the list looks right, or to `off` to keep every file.

The sweep stops on its own, moving nothing and logging an `ERROR`, when more than 1000 files would go
or when more than 25 would go and they are over 10% of the files. If the first clean-up after the
upgrade is that large and the list is right, set `ATTACHMENT_FILE_SWEEP_MAX_FILES` (and if needed
`ATTACHMENT_FILE_SWEEP_MAX_SHARE_PERCENT`) high enough in `.env` for one night, restart
`celery-worker`, and remove the line again the next day. The attachments directory must belong to
one instance only. See [Configuration](configuration.md#key-variables) for these settings.

### Credential broker history (migration `0160`)

Migration `0160` rewrites every row of the credential audit log once (`credential_audit_logs`, to keep each
row's system name and agent login), so its time grows with that table. Its downgrade deletes the audit rows of
external systems and agents deleted after the upgrade.

## Upgrading to 0.18.0

### Relation history shows each side again

From 0.14.0 to 0.17.x, a relation created as `follows`, `blocked`, `duplicated` or `copied_from`
was written to both issues' history with the type turned round ("A follows B" read "precedes B" on
A). Migration `0107` corrects these entries for every relation that still exists. You don't need
to do anything: it runs on its own when the `api` container starts.

Entries of relations deleted since can't be told apart from correct ones and keep the turned type.

### Recording metadata and the `celery-media` worker

0.18.0 reads the duration and codecs of meeting recordings with ffprobe, in a new, isolated
`celery-media` container (see [Recording metadata](configuration.md#recording-metadata)).

1. Add a `MEDIA_VALKEY_PASSWORD` to `.env` (run `make configure` again, or add a random value of
   letters, digits and `-._~`). Compose stops with "MEDIA_VALKEY_PASSWORD is not set" until it is
   there. The bundled Valkey creates the `specivo-media` user with it.
2. Take the new `docker-compose.yml`: it adds the service and an internal `media` network that
   Valkey joins. If `REDIS_URL` names your own server, create the user there and set
   `MEDIA_REDIS_URL` (see the configuration page).
3. `docker compose up -d` as usual.

The image now includes Debian's `ffmpeg` package, so it is about 585 MB larger on disk. Migration
`0110` adds the metadata columns and marks recordings already stored as pending; the worker probes
them within the hour. New recordings are stored under `attachments/meeting-media/`, the only
directory the media worker sees. An upload that ffprobe cannot read as a recording with sound is
deleted, and the meeting says why (see
[Unreadable uploads are deleted](configuration.md#rejected-recordings)). This includes recordings
already stored when the worker probes them, so take a backup of the data directory first. The `celery-media` worker now runs one task at a time
in its own process (`--pool=solo`); take the new `docker-compose.yml`.

Recordings are played from `GET /api/v1/projects/<key>/meetings/<n>/media/stream/` and downloaded
from `.../media/download/` (`media.url` and `media.download_url` in the meeting). A recording whose
probe crashed ffprobe is download only: `media.download_only` is true, `media.url` is null and the
stream route answers `409 media_download_only`. The general
attachment routes answer `404` for a recording, to administrators too. Take the new
`nginx/default.conf`: it adds a location for these routes. Behind a proxy of your own, make sure it
forwards the `Range` header for them and does not cache the answers.

### Issues remember whom an agent created them for

Migration `0119` adds `issues.on_behalf_of_id` and fills it from each issue's creation history
(see [Use a dedicated service account](../ai-agents/api-keys.md#use-a-dedicated-service-account)).
It runs on its own; you don't need to do anything. Issues an agent created without a description
before this release have no such history entry and stay unmarked.

An agent's own issues now follow the person it works for (see
[Issues an agent creates for a person](../ai-agents/api-keys.md#issues-an-agent-creates-for-a-person)).
An agent that works for a person no longer counts an unmarked issue it created as its own: where
its role shows only its own issues it stops seeing such issues, it stops seeing the private ones
under any role, and it loses the rights it held only as their author (resolving threads, adding
files with *Create issues* alone). To count them, run as the database owner:

```sql
SELECT i.id, i.subject, u.login
  FROM issues i JOIN users u ON u.id = i.author_id
 WHERE u.is_service_account AND u.works_for_id IS NOT NULL AND i.on_behalf_of_id IS NULL;
```

If an agent still needs some of them, assign them to it or give it a role that shows all issues.
Only for an agent that has always worked for the same person, you may mark its issues for that
person yourself:
`UPDATE issues SET on_behalf_of_id = <person id> WHERE author_id = <agent id> AND on_behalf_of_id IS NULL;`

### Schema clean-up

Migration `0108` brings the database in line with the models: two API key columns become `BIGINT`,
`external_systems.is_active` becomes `NOT NULL`, and three unused indexes are dropped. Migration
`0109` makes the reporter API key columns of `ai_usage_entries` and `agent_work_activities`
`BIGINT` too. Both run on their own; you don't need to do anything. Changing a column type
rewrites the table under an exclusive lock (`journals` and `agent_sessions` in `0108`,
`ai_usage_entries` and `agent_work_activities` in `0109`), so on a large instance the upgrade can
take a few minutes of downtime.

Migration `0114` makes the ids of comments, history entries and search chunks `BIGINT`, drops
indexes that other indexes already cover, and indexes foreign keys that had none. It runs on its
own. It rewrites `journals`, `journal_details`, `search_sources`, `search_chunks`,
`chunk_embeddings`, `attachments`, `import_id_map` and the tables that point at `journals`, so this
upgrade takes longer than usual; rebuilding the vector index of `chunk_embeddings` takes most of
it. Its downgrade refuses once an id has gone past the `INTEGER` range.

Migration `0115` stores embeddings as half-precision vectors (`halfvec`) in one partition per
embedding model, each with its own vector index. It runs on its own: it copies the stored vectors
(nothing is embedded again) and rebuilds the vector index, which takes most of its time; the
embeddings then take about half the disk space. The old table is dropped only when the migration
finishes, so it needs free disk for the old and the new copy at once. Its downgrade gives back the
old tables, with the vectors rounded to half precision.

## Upgrading to 0.17.0

### The bundled database is now PostgreSQL 19

The `db` service now runs `pgvector/pgvector:pg19` unless `SPECIVO_PG_IMAGE` in `.env` says
otherwise. An existing bundled database is PostgreSQL 18, so after `docker compose pull` and
`docker compose up -d` the database **refuses to start** and says so (see
[Why a script](#why-a-script)); Specivo stays down until you choose one of these:

- **Move to PostgreSQL 19** (recommended). The script starts your database on 18 with `--from`,
  moves it and switches `.env`:

    ```bash
    scripts/pg-upgrade.sh --from pgvector/pgvector:pg18 pgvector/pgvector:pg19
    ```

    Read [Upgrading PostgreSQL](#upgrading-postgresql) first: back up, check the disk space.

- **Stay on PostgreSQL 18** for now, which 0.17.0 still supports:

    ```bash
    # .env
    SPECIVO_PG_IMAGE=pgvector/pgvector:pg18
    ```

    then `docker compose up -d`. Upgrade later with `scripts/pg-upgrade.sh pgvector/pgvector:pg19`.

To avoid the stop altogether, add that line to `.env` **before** you pull 0.17.0. With your
[own database](configuration.md#external-database-and-redis) nothing changes.

## Upgrading to 0.16.0

0.16.0 runs ten database migrations, `0092` to `0101`. They run on their own when the `api` container
starts, as in every upgrade. Take the usual [backup](backup-restore.md) first: the first one deletes
data (see below), and there is no way back to 0.15.0 without the dump.

| Migrations | What they do |
|---|---|
| `0092` | Replaces the notification and notification preference tables (see below). Needs PostgreSQL 15 or later; the bundled image is PostgreSQL 18. |
| `0093` | Adds two indexes on the history, so deleting a user is faster. |
| `0094` | Records how each time entry was logged (`source`). Existing entries become `manual`. |
| `0095`, `0096` | Store measured agent time and agent work activity. |
| `0097` to `0101` | Add the agent sessions tables and fields. `0097` also reclassifies some existing connections and clears their client name and version; no rows are deleted. |

### Notifications are rebuilt, and old ones are deleted

Notifications now have a kind, a reason, and read and done states, and repeat events on one issue
are grouped while unread. Migration `0092` **deletes all existing notifications and every person's
notification preferences**. Everyone starts with the defaults and can set them again in
[Notification settings](../notifications/settings.md). E-mail about status and field changes on
watched issues is now **off** by default; other e-mail follows the new delay and grouping
rules described in [Notifications](../notifications/index.md#e-mail).

Read or done notifications are deleted 90 days after their last event, unread ones after twice that.
Set `NOTIFICATION_RETENTION_DAYS` in `.env` to change it (`0` keeps everything).

Comments and changes made through MCP, repository hooks, commit commands and sprint completion now
send notifications like changes made in the browser, and an @mention in an issue description
notifies the newly mentioned people.

### Live updates need WebSockets through your proxy

Signed-in pages now keep a WebSocket open at `/ws/` (after the `STEALTH_PREFIX`) for live updates.
Take the new `nginx/default.conf` with the release; it has a block for that path. If you replaced it
with your own file, or another proxy stands in front of Specivo, follow
[Live updates (WebSockets)](configuration.md#live-updates-websockets): allow the upgrade on `/ws/`,
keep idle connections open for well over 25 seconds, and pass `Host` on unchanged or set `APP_URL`
to the address people use. Until then pages fall back to checking for notifications every minute.
If you start uvicorn yourself, add `--ws-max-size 65536`. To switch the feature off, set
`REALTIME_ENABLED=false`; the other `REALTIME_*` settings are optional limits, listed in
[Configuration](configuration.md#live-updates-websockets).

### Client addresses behind your own proxy

The live updates limits count connections per client address, and the audit log and rate limits have
always needed the real one. If a proxy of your own (nginx on the host, Caddy, Traefik, a CDN) sits in
front of the bundled nginx, set `TRUSTED_PROXY_HOPS=2` in `.env`, keep `TRUSTED_PROXIES` as it is, and
publish the bundled nginx on loopback only with `SPECIVO_PORT=127.0.0.1:9933`. The symptom of a
missing setting is that every sign-in, audit log row and session shows one address from the bundled
network. See
[Client addresses behind a proxy](configuration.md#client-addresses-behind-a-proxy).

### Agent sessions are rebuilt

Agent sessions now list each conversation with its subagents and every issue it worked on. After the
upgrade Specivo builds them from the data it already has, in the background, as long as the worker and
scheduler containers run. The **Agent sessions** page says *Agent sessions are being rebuilt* until it
has finished. Without a worker, run
`docker compose exec api python -m specivo.cli.rebuild_agent_sessions --apply` once. See
[Rebuilding agent sessions](../ai-agents/capabilities.md#rebuilding-agent-sessions-operators).

Specivo no longer assigns usage to a session from overlapping times. A usage record belongs to a
session only by the client's session id; records sent without one stay on the AI usage pages and show in
no session. Connections without a session id are tied to a client session by the issues they marked.

### Time entries logged by agents before 0.16.0

Time entries written before 0.16.0 are all marked `manual`, also the ones agents logged with
`specivo_log_time` or a timer under a person's account, so their hours still count as people's
hours. To mark them as agent-logged, find the MCP call each one was written with in the
[audit log](audit-log.md) and mark it where the match is unambiguous:

```bash
docker compose exec api python -m specivo.cli.backfill_time_entry_source            # dry run: counts only
docker compose exec api python -m specivo.cli.backfill_time_entry_source --apply    # mark the matched entries
```

The command never changes hours, dates, comments or authors, and is safe to run again. `--since` and
`--until` (dates) limit the range. Entries whose audit rows have already been dropped by
`AUDIT_LOG_RETENTION_MONTHS` stay `manual`.

### The audit log records REST API writes

Requests made with an API key or token through the REST API are now in the
[security audit log](audit-log.md#rest-api-requests): each write, and a summary of the reads. Expect
more rows, and keep an eye on the size if your agents are busy. The audit log's own filters now take
the event type, user and project by search, and show times with seconds.

### AI model prices

The bundled price files are refreshed for the release. A model that had no price now gets one, and
usage already stored for it is priced again the first time the workers start. Usage reported as
`opencode-go/<model>` or `opencode/<model>` is priced at the model owner's list price. Prices an
administrator set by hand are never touched. See [AI model prices](ai-model-prices.md).

### `SECRET_KEY` now lives in `.env`

Docker Compose has no built-in `SECRET_KEY` any more, and it reads settings from `.env` only; the
`.env.local` file is gone. Before 0.16.0 the stack started with a public default key when `.env` had
no `SECRET_KEY`, which is what happened on installs made with `make configure`: it wrote the key into
`.env.local`, and a plain `docker compose up -d` never passed it to the containers. Anyone could then
sign tokens for that stack. The application now also refuses to start with a placeholder or a key
published in the source code.

Keep the key you use today. Do not generate a new one: a different key signs everyone out and makes
the secrets Specivo stores encrypted (single sign-on client secrets and the ID tokens kept on
single sign-on sessions) unreadable. Specivo keeps running, and the provider list shows
**Unreadable, re-enter it** until you enter each client secret again.

If your stack ran with the old public default key, there is no key worth keeping: Specivo now
refuses that key. Generate a new one (see [SECRET_KEY](configuration.md#secrets-secret_key)), put it in
`.env`, and expect everyone to sign in again and to re-enter stored single sign-on client secrets.

In the directory that holds `docker-compose.yml`, run these steps:

1. **Find out where your key is.**

    ```bash
    grep -c '^SECRET_KEY=' .env
    grep -c '^SECRET_KEY=' .env.local
    ```

    A `1` on the first line: the key is in `.env`, and nothing more is needed for it. If the
    second command reports a `1` as well, the two files hold a key each. `make up` used the one in
    `.env.local`, and a plain `docker compose` the one in `.env`; compare the hashes below to find
    out which one the running stack uses, and keep that one in `.env`.

2. **Move it, if it only lives in `.env.local`.** Copy the whole `SECRET_KEY=...` line into `.env`
   with a text editor. Then move every other setting you need from `.env.local` into `.env` too, for
   example SMTP or CAPTCHA values or a `SPECIVO_SSO_SECRET_*` variable, because nothing reads
   `.env.local` now. Keep `.env` private, and delete `.env.local` when it is empty of anything you
   need:

    ```bash
    chmod 600 .env
    ```

3. **Check the result without printing the key.**

    ```bash
    docker compose config > /dev/null && echo ok
    ```

    `ok` means compose found a key. Without one it stops and says that `SECRET_KEY` is not set. Add
    the line to `.env` and try again.

    If you cannot tell which key the running stack uses, ask the container, comparing hashes so the
    key never appears on screen:

    ```bash
    docker compose exec api sh -c 'printf %s "$SECRET_KEY" | sha256sum'
    docker compose run --rm --no-deps -T --entrypoint sh api -c 'printf %s "$SECRET_KEY" | sha256sum'
    ```

    The first command asks the running stack, the second asks what Compose now reads from `.env`.
    Equal hashes: `.env` holds the key in use. Different hashes: the stack runs with another key
    (`.env.local`, a shell variable, or the old default). Put the key you want to keep in `.env`.

Installs started from a source checkout with `make dev-up` need nothing: the development stack
carries its own key.

### The bundled database and cache server get passwords

Before 0.16.0 the bundled PostgreSQL had the fixed password `specivo`, written into the default
`DATABASE_URL`, and the bundled Valkey (Redis before it) had no password at all. The `db` and `valkey`
services publish no port, but on a host with other users anyone who can start a container, or reach
Docker's bridge network, could connect. Both now have a random password that you set in `.env`:

| Setting | What it does |
|---|---|
| `POSTGRES_PASSWORD` | The password of the bundled PostgreSQL. `docker-compose.yml` builds `DATABASE_URL` from it, and stops with "POSTGRES_PASSWORD is not set" when it is missing. |
| `VALKEY_PASSWORD` | The password of the bundled Valkey. The server requires it, and `docker-compose.yml` builds `REDIS_URL` (`redis://:<password>@valkey:6379/0`) from it. |

Use values of letters, digits and `-._~` only, because they go into URLs unencoded. The commands
below generate such values and write them without showing them.

PostgreSQL applies `POSTGRES_PASSWORD` only when it first creates its data directory. Your database
already exists with the password `specivo`, so a new value in `.env` does nothing by itself: change the
password inside the database too (step 5 of the Valkey steps below does that). Specivo refuses to start
with `specivo` as the password of the bundled database, so it cannot stay. A new install has an empty data directory, and `make configure`
generates both passwords. Valkey takes its password at every start, so changing `VALKEY_PASSWORD`
later needs only a restart.

A database or cache server of your own, named in `DATABASE_URL` or `REDIS_URL`, is not affected: those
URLs win over the bundled defaults. If `.env` sets `DATABASE_URL` for your own database, you need no
`POSTGRES_PASSWORD`. `VALKEY_PASSWORD` is still required while the `valkey` service is in
`docker-compose.yml`; set it to any generated value, or remove the service.

The same release refuses a weak `KILL_TOKEN`. The token is optional: unset, the token path of the
kill switch is off. A value that is set must be at least 32 bytes and not a placeholder, or Specivo
does not start. Generate one with `python3 -c "import secrets; print(secrets.token_urlsafe(48))"`.

### The bundled cache server is now Valkey

The bundled cache server is now [Valkey](https://valkey.io) 9 (`valkey/valkey:9-alpine`)
instead of Redis 7 (`redis:7-alpine`). Valkey is a BSD-3-licensed fork of Redis that speaks the same protocol, so
Specivo works as before. The bundled service is also renamed: it is called `valkey` in
`docker-compose.yml`, not `redis`, its data lives in `<SPECIVO_DATA_DIR>/valkey/` instead of
`<SPECIVO_DATA_DIR>/redis/`, and the default `REDIS_URL` is now `redis://:<VALKEY_PASSWORD>@valkey:6379/0`
(see [the passwords](#the-bundled-database-and-cache-server-get-passwords)). The setting itself is
still called `REDIS_URL`.

Valkey starts on a new, empty directory, so the data of the bundled Redis is not carried over. That
data is temporary only: background tasks waiting in the queue, rate-limit counters, caches, MCP agent
sessions, revocation markers and sign-ins in progress. Step 7 says what losing it means.

If you point `REDIS_URL` at your own Redis 7 or 8 server, you can keep it: in step 3 leave that line
alone, and step 7 does not apply. Steps 2 and 6 still remove the bundled `redis` container and its data directory if
your old stack started them. This release changes only the bundled server.

Run these commands in the directory that holds `docker-compose.yml` and `.env`, in this order:

1. **Stop the old stack**, still with the old `docker-compose.yml`. Note the time: step 7 counts
   from it.

    ```bash
    docker compose stop
    ```

2. **Remove the old `redis` container.** The new `docker-compose.yml` no longer declares it, so
   remove it now, while the old file still knows the service:

    ```bash
    docker compose rm -f redis
    ```

3. **Edit `.env`.** This one pass covers the three settings that changed: `REDIS_URL`, the
   passwords and `SECRET_KEY`. Look at what the file has now, without printing the secrets:

    ```bash
    grep -nE '^(DATABASE_URL|REDIS_URL|POSTGRES_PASSWORD|VALKEY_PASSWORD|KILL_TOKEN)=' .env | sed -E 's/=.*/=.../'
    ```

    - **`REDIS_URL`.** If the line names the bundled server (`redis://redis:6379/0`, or
      `redis://valkey:6379/0`), **delete it**: Compose now builds the URL, with the password, from
      `VALKEY_PASSWORD`. Keep the line only when it points at your own server. If the old host
      stays in a line you keep, the `api` container cannot reach the cache server and does not
      start.
    - **`DATABASE_URL`.** If the line is `postgresql+asyncpg://specivo:specivo@db:5432/specivo`
      (what `make configure` wrote before 0.16.0), **delete it** as well, for the same reason. Keep
      it only when it points at your own database.
    - **`VALKEY_PASSWORD`.** Add a generated one. This command appends it without printing it:

        ```bash
        printf '\nVALKEY_PASSWORD=%s\n' "$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')" >> .env
        ```

    - **`POSTGRES_PASSWORD`**, for the bundled database. Delete the existing
      `POSTGRES_PASSWORD=specivo` line if there is one (two lines with the same name are a
      mistake), then append a generated one. Step 5 changes it inside the database:

        ```bash
        printf '\nPOSTGRES_PASSWORD=%s\n' "$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')" >> .env
        ```

      With `DATABASE_URL` pointing at your own database you do not need it.
    - **`KILL_TOKEN`.** If you set one, it must pass the new check (see above); otherwise remove it.

    Do the `SECRET_KEY` and `.env.local` change in
    [`SECRET_KEY` now lives in `.env`](#secret_key-now-lives-in-env) while the file is open. Then
    check that Compose accepts the file:

    ```bash
    docker compose config > /dev/null && echo ok
    ```

4. **Take the new files and pull the images.** Update your clone to the release: it brings the new
   `docker-compose.yml` and `nginx/default.conf`. If you pin the version, set
   `SPECIVO_VERSION=0.16.0` in `.env` first. Then pull:

    ```bash
    git pull        # or, to stay on the release tag: git fetch --tags && git checkout v0.16.0
    docker compose pull
    ```

    If you edited `docker-compose.yml`, `git pull` may stop on a conflict: carry your changes over to
    the new file. On a host without internet, transfer and load the images as in
    [Air-gapped install](air-gapped.md) instead of `docker compose pull`.

5. **Start the new stack.** To close the revocation window described in step 7, wait until
   `ACCESS_TOKEN_EXPIRE_MINUTES` minutes (default 15) have passed since step 1.

    If you set a new `POSTGRES_PASSWORD` in step 3 for the bundled database, change it inside the
    database first. Start only the database and wait until it is healthy (`--wait`), then set the
    password from the container's own environment (the password is on no command line and not in
    your shell history):

    ```bash
    docker compose up -d --wait db
    docker compose exec -T db sh -c 'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
    \getenv role POSTGRES_USER
    \getenv pw POSTGRES_PASSWORD
    SET log_min_error_statement = panic;
    SET log_statement = 'none';
    ALTER ROLE :"role" PASSWORD :'pw';
    SQL
    ```

    It must print `ALTER ROLE`; an error stops it (`ON_ERROR_STOP`). The statement is kept out of the
    database log. The password is read inside `psql` from the container's environment, so it is on
    no command line you type or in your shell history. Skip this when you use your own database. The `psql`
    inside the container signs in over the local socket, which needs no password, so this works even
    though the old password is not the one in `.env`.

    Then start everything. `--remove-orphans` also removes a `redis` container that is still there,
    for example when you skipped step 2:

    ```bash
    docker compose up -d --remove-orphans
    ```

    Valkey starts on the new, empty `valkey/` directory, with the password. The `api` container
    applies the migrations and becomes healthy as in every upgrade. If it does not, run
    `docker compose logs api`: a database `password authentication failed` means `POSTGRES_PASSWORD`
    and the password inside the database differ (repeat the `ALTER ROLE` above; the old
    `specivo` cannot come back, Specivo refuses it), and a Valkey `Authentication required` means `REDIS_URL` in `.env` still names
    the bundled server without a password (delete the line).

6. **Delete the old Redis data.** Nothing reads `<SPECIVO_DATA_DIR>/redis/` any more. Its files
   belong to the cache server's user, so you need `sudo`. With the default data directory:

    ```bash
    sudo rm -rf ./specivo-data/redis
    ```

7. **What the empty cache server means:**

    - Web sign-ins are kept, because they are stored in the database. MCP agents start a new
      session by themselves. Background tasks that were still waiting in the queue are dropped.
    - Revocation markers and blocked access tokens are not carried over. A session you signed out
      or revoked in the last `ACCESS_TOKEN_EXPIRE_MINUTES` minutes (default **15**) before step 1
      may work again until its access token expires. Keeping the API stopped for
      `ACCESS_TOKEN_EXPIRE_MINUTES` minutes, counted from step 1, before step 5 closes that window:
      every access token issued before the revocation has then expired.
    - Sign-ins that were in progress at the upgrade, such as single sign-on logins not yet
      finished, must be started again.

### Runtime versions

The image now runs Python 3.14 on Node 24 at build time, and the bundled cache server is Valkey 9
(`valkey/valkey:9-alpine`) instead of Redis 7. `docker compose pull && docker compose up -d` takes care of
the image; follow the steps in the Valkey section above for the cache server. If you run Specivo from source, you need Python 3.14 or later. An
external Redis can stay as it is.

## Upgrading to 0.13.0

### The pg_trgm and btree_gist extensions

The migrations create two PostgreSQL extensions: `pg_trgm`, for the
[similar issue suggestions](../issues/creating.md#similar-issues), and `btree_gist`, for the [AI model
prices](ai-model-prices.md). The bundled database needs nothing. On an external database the
migration role needs `CREATE` on the database (both are trusted extensions, no superuser needed); on
Azure flexible server, add `pg_trgm` and `btree_gist` to `azure.extensions` first. See
[Configuration](configuration.md).

### AI model prices replace the agent cost tables

The unused `agent_token_logs` and `model_cost_configs` tables are dropped, with their unmounted
API routes. The new [AI model prices](ai-model-prices.md) table is filled with the bundled price
list; a model's first bundled price is valid from 1 January 2000, so older usage is priced too.

### Fill in the link graph

"Mentioned in" on issues and "Linked from" on wiki pages come from a stored link graph. New and
edited texts are linked as they are saved. After an upgrade, or after restoring an older dump, each
project that was never fully indexed is rebuilt automatically: an hourly background task queues the
rebuild, so you do not need to do anything as long as the worker and scheduler containers are
running. The **Link graph** card in the project's settings shows **Last rebuilt:**, or **Not indexed
yet — rebuild queued** until it has run.

Without a worker and scheduler, run this once to link what was already written:

```bash
docker compose exec api python -m specivo.cli.rebuild_links
```

Project managers can do the same per project with **Rebuild link graph** in
[Project settings → Search](../wiki/history-linking.md#the-project-link-graph).

### Metadata values are validated

Metadata schemas now refuse values that do not match them, from the issue page, the REST API and AI
agents. Only what a save changes is checked: an issue that already holds a value that breaks its schema
stays editable, but a write to that field is refused until it matches (for a list, such as `commits`,
that includes appending to it). [What is refused](../metadata/values.md#what-is-refused) has the
details. Agents that wrote short or malformed values now get an error that names the field.

Nothing has to be fixed before upgrading. Afterwards, list the issues that hold values not matching
their schemas, and fix them so people and agents can keep writing to those fields:

```bash
docker compose exec api python -m specivo.cli.admin metadata-check
docker compose exec api python -m specivo.cli.admin metadata-check --project ACME
```

It prints, per project and schema, how many issues fail, which fields, and the issue keys. It never
prints values and changes nothing. Run it again after tightening a schema.

### Workflow field rules apply

Field rules created through the admin API (required or read-only fields per status) are enforced now,
on every save of an issue, judging only what the save changes. An instance without rules sees no
change. A rule naming an unknown field is refused. See
[Field rules](../issues/statuses-workflow.md#field-rules).

## Upgrading to 0.11.0

Version 0.11.0 moves the Redmine import out of Specivo. Specivo now only loads import bundles;
migration tools write them. Nothing changes for an instance that never ran the direct import.

### The direct Redmine import is removed

`import_data --source redmine`, `make import-redmine` and the `importers` extra are gone, and so is
the import-source plugin hook. To move from another tracker, see [Importing from another tracker](importing.md); for Redmine use the
[Redmine migration tool](https://github.com/specivo/redmine-migration-tool/blob/main/docs/migrating-from-redmine.md), which writes a bundle that
`python -m specivo.cli.import_data --source bundle` loads. Update scripts and scheduled jobs that used the old
options.

### Re-key an earlier direct import before loading a bundle

If you imported with the old direct import, its rows are keyed by the masked database URL, while a
bundle is keyed by the instance its manifest names. Move them to the bundle's key first, so the
bundle adds to the earlier import instead of duplicating it:

```bash
# Move the scope (leave out --yes first for a dry run that checks and counts)
python -m specivo.cli.admin import-map rename --system redmine \
    --from 'postgresql://redmine:***@db.internal/redmine' --to tracker.example.com --yes
# Then load the tool's bundle as a continuation of that import
python -m specivo.cli.import_data --source bundle --path /data/exports/redmine --continue-import
```

Run `import-map list` to see the current key. The
[bundle format](https://github.com/specivo/specivo/blob/main/docs/import-bundle/v1.md) describes
`source.system` and `source.instance`.

## Upgrading to 0.10.0

Version 0.10.0 adds single sign-on and three migrations (0041 to 0043), which the entrypoint applies
on startup. Nothing has to be configured to keep working as before: single sign-on is off until you
add a provider, and people who are signed in stay signed in. Check the following.

### The bundled stack gets a `proxy` network

Take the new `docker-compose.yml`. It puts `nginx` and `api` on a new network, `proxy`, with nginx at
the fixed address `10.213.47.2`, so that Specivo can trust exactly that address when it reads the
client's address from `X-Forwarded-For` (see
[Client addresses behind a proxy](configuration.md#client-addresses-behind-a-proxy)).

- If `docker compose up -d` stops with "Pool overlaps", the range is already used on your host. Set
  `SPECIVO_PROXY_SUBNET` and `SPECIVO_NGINX_IP` in `.env` to a free range and address, then run it
  again.
- If you keep your own Compose file, add the network the same way, or set `TRUSTED_PROXIES` to the
  address of your proxy. With `TRUSTED_PROXIES` empty, the address of the connection is the client:
  behind a proxy every person then shares one rate-limit bucket and one address in the audit log.
- If another proxy (Caddy, Traefik, a CDN) sits in front of the bundled nginx, set
  `TRUSTED_PROXY_HOPS=2`. Only the proxies you list in `TRUSTED_PROXIES` can name the client, and
  `TRUSTED_PROXY_HOPS` says how many there are in a row.
- If you replaced `nginx/default.conf` with your own, keep
  `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;`. You can also take over the new
  `specivo_no_query` access log format from the bundled file: the access log no longer contains
  query strings, which can carry the code and state of a single sign-on sign-in and one-time tokens
  from links. Delete or rotate old access logs if you want those gone.

### Signing out changed

- The **Sign out** button is a form that posts to `/logout/`. A bookmark or link to `/logout/` opens
  a "Sign out?" page and does not sign anyone out.
- `POST /api/v1/auth/logout/` answers `200` with `{"end_session_url": ...}` instead of `204`. The
  value is `null` unless the session came from a single sign-on provider that supports signing out at
  the provider. A script that checks for exactly `204` must accept `200`.
- Signing out now ends the session on the server and revokes its access token at once. Before, both
  stayed valid until they expired.
- A password reset, by email, by an administrator or from the command line, ends every session of
  the account.

### Administrator API keys do less

An administrator's API key is refused with `403` and the code `api_key_not_allowed` for resetting
passwords, unlocking or reactivating users, creating people or administrators (service accounts are
still allowed), creating keys for other users and changing single sign-on settings. Automation that
did any of this with a key must run as a signed-in administrator instead. See
[What an administrator's key cannot do](../ai-agents/api-keys.md#what-an-administrators-key-cannot-do).

### Deactivated users

Administrators can deactivate and reactivate users (**Administration → Users**, on the user's page).
Deactivating ends every session and switches off the user's API keys; reactivating does not switch
the keys back on.

### If you turn on single sign-on

- Set `APP_URL` first: the redirect and logout addresses are built from it.
- Client secrets stored in Specivo are encrypted with a key derived from `SECRET_KEY`. If you rotate
  `SECRET_KEY`, open each provider and enter its client secret again. Back up `.env` with the
  database dump; see [Backup & restore](backup-restore.md#what-depends-on-secret_key).
- Register the redirect URI, and the back-channel logout URI if you use it, at your identity
  provider. See [Single sign-on](single-sign-on/index.md).
- Keep a way back in: [Getting back in](configuration.md#single-sign-on-getting-back-in).

The migrations also remove the unused `github_id` and `google_id` columns of the users table.

## Upgrading to 0.9.0

Version 0.9.0 adds eight migrations (0033 to 0040), which the entrypoint applies on startup like any
other. Most of it needs no action, but a few things are worth doing or checking afterwards.

### The containers no longer run as root

The `api` and Celery containers, and the commands you run with `docker compose exec api ...`, now
run as the unprivileged user `specivo` (UID/GID `10001`). Take the new `docker-compose.yml`: its
`init-data` service runs once as root before `api` starts. It gives the app its own subdirectories
of the data directory, `attachments/`, `avatars/`, `models/`, `state/` and `logs/app/`, including
the files an older version wrote there as root, and moves `.bootstrap.json` into `state/` if it is
still there. On the first start this can take a moment on a large attachments folder; later starts
skip directories that already belong to the app.

- Stop the app containers before `docker compose up -d`, as in
  [Pull and restart](#2-pull-and-restart): `init-data` must not run while an old `celery-worker`,
  `celery-embeddings` or `celery-beat` container is still up.
- It does not enter directories the app already owns. If it reports one that holds files of root,
  stop all app containers and run `docker compose run --rm init-data fix-permissions --all`.

- The data directory itself stays with root (or with you), as do `logs/`, `postgresql/`, `valkey/`
  and `logs/nginx/`: the app cannot change entries at the top of the data directory.
- The app's log file moves from `logs/specivo.log` to `logs/app/specivo.log`. The old file is left
  where it is; delete it when you no longer need it.
- If one of the app directories is a symlink, sits on another filesystem or belongs to another
  user, `init-data` leaves it alone and logs a warning. Mount the target at that path instead of
  symlinking, or run `sudo chown -R 10001:10001` on it yourself.
- If you keep your own Compose file, add the `init-data` service and make `api` depend on it, or
  prepare the directories yourself before you start the new image:
  `cd <SPECIVO_DATA_DIR> && sudo mkdir -p attachments avatars models state logs/app` and
  `sudo chown -R 10001:10001 attachments avatars models state logs/app`.
  Without that the api logs a warning at start and uploads fail.
- Other host directories mounted into the app containers (custom theme or error-page folders, a
  directory holding files for an import) must be readable by UID `10001`.
- To run with no root step at all, set `user: "10001:10001"` on `init-data`, `api` and the Celery
  services in `docker-compose.override.yml`; `init-data` then changes nothing. The image also
  works with a read-only root filesystem (`read_only: true` plus a `tmpfs` for `/tmp`).
- The image now has its own `HEALTHCHECK`, so `docker ps` shows the health of every Specivo
  container.

### Rebuild the search index

Searching for an issue key such as `ACME-42` now works in every search mode. Older text has to be
re-indexed before a *mention* of a key in it is found, so the migration flags the index as needing a
rebuild. Until you run it, an issue is still found by its own key. Rebuild it once:

- in the web UI, under **Administration → Settings**, with **Reindex now**; or
- from the command line:

  ```bash
  docker compose exec api python -m specivo.cli.reindex_fts
  ```

The reindex runs in small batches, so Specivo stays usable while it works. Text edited after the
upgrade is indexed as you save it. The notice next to the button reads "Search language changed",
which is the same flag the language setting uses; it clears when the reindex finishes.

### Comments become searchable, and indexing follows every change

Before 0.9.0 a comment could not be found by any search until someone ran the embedding backfill,
and edited issues and wiki pages kept their old text in semantic search. Now every change is
indexed as it is saved: keyword search sees it at once, and a new `celery-embeddings` container adds
the embeddings for semantic search a few seconds later. See
[How content is indexed](semantic-search.md#how-content-is-indexed).

- Migration 0037 makes existing comments searchable by keyword. It follows your
  `SEARCH_INDEX_COMMENTS`, `SEARCH_MIN_COMMENT_LENGTH` and `SEARCH_EXCLUDE_BOT_COMMENTS` settings.
  Nothing to do.
- Take the new `docker-compose.yml`: it adds the `celery-embeddings` service, which runs the
  embedding jobs in one process so the model is loaded once (`EMBEDDING_WORKER_CONCURRENCY`, default
  `1`). If you keep your own Compose file, add the service, or set `EMBEDDING_QUEUE=celery` so
  `celery-worker` runs the jobs. It mounts the same data directory, so the model files need no
  moving.
- If you use semantic search, run the backfill once after upgrading so the comments and the edits
  made before the upgrade get embeddings too. It also indexes every attachment (including those
  without a description and those on wiki pages) and drops the chunks of comments your settings
  exclude. Without the model files it writes keyword chunks only and says so, which is harmless:

  ```bash
  docker compose exec api python -m specivo.cli.backfill_embeddings
  ```

  A scheduled backfill, if you set one up, is no longer needed.
- `make download-model`, `make backfill-embeddings`, `make reindex-fts` and `make import-data` now
  run in the `api` container of whichever stack the directory has, so they work from a release
  bundle too. The model download is now `python -m specivo.cli.download_model`, which checks
  checksums; the release bundle's `configure.py` moved to `scripts/configure.py`.

### Semantic search gets a vector index

Migration 0038 builds an HNSW index on the stored embeddings, so semantic and hybrid search no
longer compare the query with every chunk (see [Vector index](semantic-search.md#vector-index)).

- The index is built with `CREATE INDEX CONCURRENTLY`: Specivo keeps working while it builds, but
  the migration, and so the start of the `api` container, waits until it is done. Expect seconds
  for a few tens of thousands of chunks (about 30 seconds for 100,000 on a laptop) and minutes for
  millions. Count yours first with
  `docker compose exec db psql -U specivo -d specivo -c "SELECT count(*) FROM chunk_embeddings"`.
- Building is much faster when the index fits in PostgreSQL's `maintenance_work_mem` (64 MB by
  default; budget roughly 2 KB per chunk). PostgreSQL logs a notice when it does not fit. On a large
  install, raise it for the upgrade, for example with
  `ALTER SYSTEM SET maintenance_work_mem = '1GB'; SELECT pg_reload_conf();`, and set it back after.
- It needs pgvector 0.8 or later to be used, which the bundled `pgvector/pgvector:pg18` image has. On
  an external database, check with `SELECT extversion FROM pg_extension WHERE extname = 'vector'`.
- If the build is interrupted, the next start drops the half-built index and builds it again.

### Only the bundled embedding model

The administrator API can no longer register embedding models: only the bundled local model,
`multilingual-e5-small`, is supported, and hosted (bring-your-own-key) providers are not. Migration
0039 keeps a single default model; if an older release left more than one, it keeps the local model
as the default. If the default is a model with another provider, semantic search stays off and the
logs say so once; see [Changing the model](semantic-search.md#changing-the-model) to put the local
model back.

### Check time tracking permissions

Reading time entries now needs the **View time entries** permission in the project, and logging
time needs **Log time**. Before 0.9.0, anyone who could open a project could read its time entries.
After the upgrade:

- **Reporter** and the built-in **Non member** role no longer see any time. Add **View time
  entries** to a role if its people should see it.
- **Agent** is granted **View time entries** by the migration, so service accounts can read back
  the time they log. This applies only to the role still named *Agent*. If you renamed it, or
  made your own role for agents, grant the permission yourself.
- **Manager**, which holds every permission, and **Developer** are unchanged.
- Any custom role that has **Log time** but not **View time entries** can log time and will not see
  it afterwards. Review your custom roles under **Administration → Roles**.

See [Time tracking](../projects/time-tracking.md#who-can-do-what).

### New role and tracker settings

**Administration → Roles** and **Administration → Trackers** are new. A role now has a *Users
visibility* and a *Time entries visibility* setting, and a tracker can be **Private by default**.
Every existing role and tracker starts with the values that keep today's behaviour (everyone
visible, all time entries visible, not private), so nothing changes until you edit one. See
[What a role can see](../projects/index.md#what-a-role-can-see) and
[Private by default](../issues/creating.md#private-by-default).

### Scripts that use browser cookies need a CSRF token

Calls authenticated by the sign-in cookie must now send the `X-CSRF-Token` header on
change-password, logout, logout-all, session revoke, and any other state-changing request under
`/api/v1/auth/`, except the four that are meant to work without a session: login, token refresh,
forgot-password and reset-password. The value is the `csrf_token` cookie Specivo sets on any `GET`.
A request without it is refused with `403 CSRF validation failed`. The web UI sends the header for
you.

Nothing changes for clients that use an API key or an `Authorization: Bearer` header, which is how
scripts and agents should authenticate anyway.

### Longer Markdown is refused

An issue description, comment, wiki page, version description or recurring-issue description can
now hold at most **262,144 characters**. Saving more is refused with a message giving the limit.
Content already stored that is longer, such as imported content, is kept as it is and shown as plain
text. Text that would take too long to format is also shown as plain text. See
[Size and complexity limits](../reference/markdown.md#size-and-complexity-limits).

### Search paging is capped

The REST search endpoint refuses an `offset` above 1000 with a `422`, and the MCP search tool
accepts a `limit` of 1 to 50. Clients that page deeper than that need to narrow the query instead.
The web search page clamps the offset rather than failing.

### Import command renamed

`python -m specivo.cli.import_redmine` became `python -m specivo.cli.import_data`. Update any script
or scheduled job that calls the old module by name. As of 0.11.0 the direct Redmine import is gone;
see [Upgrading to 0.11.0](#upgrading-to-0110).

The Redmine import also carries over anonymous and non-member access, a role's visibility settings
and a tracker's private default. It never turns the instance-wide anonymous access switch on.

### Other changes you may notice

- A file attached to an issue you cannot see now answers "not found" instead of downloading, and a
  project's shared versions are hidden from people who cannot open that project.
- In Markdown, a bare filename such as `![chart](chart.png)` links to the attachment of that name.
  See [Link to an attachment by filename](../issues/attachments.md#link-to-an-attachment-by-filename).
- Imported accounts can keep their old passwords. This is off until you list an algorithm in
  `LEGACY_PASSWORD_ALGORITHMS`; see [Configuration](configuration.md#imported-passwords).
