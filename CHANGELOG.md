# Changelog

All notable changes to Specivo are documented here, one line per change.
Each release also has a blog post with the details.

## [0.23.0] - 2026-12-31

### Added
- Added the **Conversations** module: a bot records the group chats of a project, and people read, search and filter them under **Chats**, with threads, replies, attachments, reactions, edits and deletions
- Added chat sources under **Admin → Conversations → Sources** and an ingest API for chat bots, with one-time connect codes and a built-in, locked **Conversation bot** role
- Added a guide for recording Telegram group chats with the separate Specivo Telegram bot
- Added a recording notice: no message of a chat is stored before its bot has posted the notice
- Added importing a Telegram supergroup's older history from its export file, with a preview; what only the file says is marked everywhere and counted nowhere
- Added "who is who" in a chat: people link their own chat accounts from their profile, or a manager maps a participant by hand
- Added clients: companies with their projects, chats and outside participants, on pages of their own, with the permission **Manage clients**
- Added client requests: what a client wrote waits until staff answer, with due times in working hours, reminders, assignment notices, creating an issue from the messages, and **My client requests** in the sidebar
- Added two reports: client requests, and clients whose issues change while their chats are silent
- Added optional AI suggestions of client requests, from an agent or the project's AI provider; a person accepts or rejects them, and automatic runs are off by default
- Added request deadlines to the project calendar and, when chosen, to calendar feeds
- Added search in what was said in meetings and chats, with their own tabs; `CONVERSATION_EMBEDDINGS` sets what semantic search covers (default: the last 12 months)
- Added chats and clients to the link graph and to context packs
- Added a `conversations` MCP toolset to read chats, work on requests and store messages
- Added retention by age for conversations, with a preview of the next run, and legal holds on chats and meetings
- Added erasure requests: an administrator erases one person from chats, meetings and copies after a preview, and can block them from being recorded again
- Added following later changes of mirrored GitHub issues: edits, closing and reopening, transfers and deletions
- Added copying new comments of mirrored GitHub issues, at most `ISSUE_MIRROR_COMMENTS_PER_HOUR` an hour for each repository (default 300)
- Added rules and filters for mirrored issues, set from GitHub labels, type, state, milestone, assignees and priority, with a trial on a real issue
- Added `scripts/replay_github_issues.py`, which mirrors a repository's already open GitHub issues with a replay key of its own
- Added optional reads from a PostgreSQL streaming standby (`DATABASE_REPLICA_URL` and the `REPLICA_*` settings)
- Added the Simplified Chinese interface and guide for 0.23.0

### Changed
- Changed how long chats and e-mail conversations are kept: from this release a daily run deletes chats older than 24 months and e-mail older than 36 for good; set `CONVERSATION_RETENTION_CHAT_MONTHS` and `CONVERSATION_RETENTION_EMAIL_MONTHS` before the upgrade to change that (`0` keeps everything)
- Changed replacing a transcript to delete the old one's edit history for good; migration `0264` does the same for transcripts replaced earlier
- Changed copying of GitHub comments to be on for repositories that already mirror issues; it starts once the GitHub webhook also sends **Issue comments**
- Changed the bundled nginx configuration for chat sources and history imports: recreate the `nginx` container, and restart `celery-worker`, `celery-embeddings` and `celery-beat` with the upgrade
- Changed deleting a project to purge its data in background batches, with progress
- Changed `STEALTH_PREFIX` to refuse a value that starts with `/clients`
- Changed internationalized email domains to show in readable form instead of `xn--…`
- Changed the bundled AI model prices to the latest snapshot

### Fixed
- Fixed the first description of an issue showing up as a change in its activity
- Fixed live updates that stayed quiet after a failed access check, and bounded how long the check may take
- Fixed the project settings page failing to open when no priority is active
- Fixed waiting repository deliveries to be retried every minute, as their schedule expects
- Fixed text that the database cannot store (such as a NUL character) causing a server error; it is refused with `422`
- Fixed keyboard focus and screen reader names of the repository dialogs, and focus and Escape in search fields
- Fixed the issue page reading its project more than once

### Security
- Rechecked permissions, membership and accounts under the row lock before writes to meetings and meeting series, so access removed meanwhile no longer lets a waiting write through
- Applied the acting person's right to read private notes to issue history and every other place that shows notes, for agents too
- Showed the text an agent typed in its session steps only to its person and administrators, and hid steps about meetings the reader may not open
- Named the person an agent worked for in the audit log of stored search queries
- Kept chat ids, which can be phone numbers, out of the nginx logs

### Internal
- 24 migrations (`0236` to `0264`, with gaps); `0264` deletes data that a downgrade does not bring back

## [0.22.1] - 2026-12-28

This is the first published release of the 0.22 series: 0.22.0 was tagged but never published. It contains everything listed under 0.22.0, and the "Upgrading to 0.22.0" steps apply.

### Internal
- Fixed tests that depended on today's date, on rows of other tests or on stale database statistics

## [0.22.0] - 2026-12-26

### Added
- Added replying to issue notifications by e-mail: a reply becomes a comment on the issue, posted as the person whose signed reply address it went to, with a "via e-mail" mark
- Added incoming mail, off until an administrator turns it on under **Admin → Incoming mail**: an HTTP source your mail server posts raw messages to, an IMAP mailbox source, and a CLI to feed in a file; limits and paths are the `MAIL_IN_*` settings
- Added the incoming mail administration pages: settings, sources, a message log with the reason for every refusal, **Process again**, health on the dashboard, raw mail purging and revoking a person's reply addresses
- Added a per-project **Replies by e-mail** choice, a reply address lifetime and key generations with a grace period for the previous one
- Added short refusal notices to the owner of a reply address when their reply is refused or attachments were left out, at most 3 an hour and 10 a day
- Added GitHub issue mirroring: a new GitHub issue creates a Specivo issue, set up per repository with **Mirror issues** on the project's **Repositories** tab (tracker, assignee, privacy, people to tell)
- Added an **On GitHub** row with the GitHub link and reporter to mirrored issues, a mirror mark in the API and MCP answers, and a mail to the mirror's people for each new issue
- Added finding a mirrored issue by its GitHub reference or number (`example-org/widgets#8`, `GitHub #8`)
- Added an external images setting under **Admin → Settings**: allow images from listed sites, or copy them into Specivo (`EXTERNAL_IMAGE_COPY_QUOTA_MB`, `EXTERNAL_IMAGE_COPY_BATCH`)
- Added the project permission **View private issues of others** (`view_private_issues`), given to the built-in Manager role
- Added a "Timer started." notice on the issue page, shown through the shared page notice like the notice about a replaced timer
- Added translations of the 0.22.0 strings in Spanish, French, Russian, Thai and Simplified Chinese, and the Simplified Chinese guide for 0.22.0

### Changed
- Changed Markdown images stored on other sites to show as a link instead of loading, until an administrator allows the site or turns on copying
- Changed rendered Markdown to keep only the classes Specivo's renderer sets, and to prefix heading and anchor ids with `user-content-`; links to `#heading` from outside need the prefix
- Changed every role with Full access to hold `view_private_issues`, so its members, and agents and the Git account holding one, now see other people's private issues; migration `0231` logs these roles
- Changed stored account email domains to IDNA A-labels (`xn--…`), so a Unicode domain and its A-label are one address; migration `0233` never merges accounts and logs pairs that hold the same mailbox
- Changed SSO, SCIM, the admin user form and email changes to refuse a domain that IDNA would rewrite (full-width letters, invisible characters, a trailing dot)
- Changed repository webhook deliveries of every kind to be retried on temporary errors, up to 5 started attempts over about 80 minutes; restart `celery-worker` and `celery-beat` after the upgrade
- Changed GitHub webhooks to accept **Issues** events; one repository mirrors at most `ISSUE_MIRROR_ISSUES_PER_HOUR` issues an hour (default 60) and holds back up to 1,000
- Changed notification mail to carry a personal `Reply-To` address and a footer line when replies by e-mail are on for the instance and the project
- Changed the bundled nginx to serve the inbound mail route `/api/v1/mail/inbound/` with its own body limit and 8 open deliveries per client
- Changed importing a transcript into a meeting whose redaction was purged to be refused for everyone, administrators included (`403` `transcript_purged_redactions`), and waiting speech transcripts of that meeting to fail
- Changed merge automation to never move a private issue (`issue_private` in the delivery log)

### Fixed
- Fixed the new project dialog to scroll on short screens and keep its buttons in view
- Fixed the project dialogs for keyboards and screen readers: dialog role, focus trap, Escape, labelled fields and keyboard colour choice
- Fixed **Edit dates** on the timeline to stay in view on phones, and the table to keep its sideways scroll after a reschedule
- Fixed speaker mappings made with a person's own key to stop reading "on behalf of" the same person
- Fixed the status of a decided meeting proposal and the day and site counts to translate as whole sentences with plural forms
- Fixed live updates to follow access changes: during a subscribe, while Valkey is unreachable, when a control message fails to publish, for anonymous access, closed and archived projects, and when an agent's person changes or issue tracking is turned off
- Fixed live update subscribes to give up after 5 seconds of stalled grant reads (close `1013`) instead of piling up
- Fixed parallel settings writes deadlocking each other
- Fixed the Russian catalogue to call an account «пользователь» throughout

### Security
- Named the people behind transcript history, verification, speaker mapping and speech jobs only to project members and administrators, and the speech service host only to meeting managers
- Hid a meeting's creator and passage and excerpt provenance names from non-members in private projects
- Made SSO and SCIM ignore only ASCII letter case when an email address links or selects an account, so a Unicode look-alike is a different address
- Treated NAT64, IPv4-compatible and site-local IPv6 addresses as non-public in the shared network safety check, kept the speech transport's limits for embedded IPv4, and moved the exchange rate feed to the shared check with pinned connections
- Redacted the token in logged Hermes event URLs, in the app log and in nginx
- Hardened incoming mail against hostile messages: bounded parsing, header-only intake, IMAP connections only to checked public addresses (`MAIL_IN_IMAP_ALLOW_PRIVATE_NETWORKS` for an internal server), and the mail source token cut from logs
- Required an aligned pass in a trusted Authentication-Results header, compared the reply's From address without Unicode case folding, and ran the sender checks before any refusal notice
- Required a browser session to download a comment's original mail, and kept reply replay records until the sender account is deleted
- Hardened GitHub issue mirroring against hostile payloads: the status line names only issues its reader may see, other events keep no issue text, a title of invisible characters falls back to the issue number, and a body with a NUL character no longer loses the delivery
- Required a browser session to allow more image sites in any external images mode

### Internal
- 11 migrations (`0206`, `0226` to `0235`); `0233` rewrites account email addresses in batches, `0234` and `0235` add indexes, the others are small
- Registered core and plugin inbound mail handlers and notification channels in spawned Celery worker children
- Added `idna` as a direct dependency

## [0.21.0] - 2026-12-24

### Added
- Added a Specivo Speech service connection: an administrator page with an encrypted key, a capabilities check, a webhook receiver and polling as a fallback
- Added speech jobs for meetings: a project opts in, then sends a recording for a transcript or a playback copy, with the job's status and "how was this made" on the meeting page, in REST and in MCP
- Added importing Specivo Speech transcripts (`speech-transcript` version 1); speaker ids that are not listed become labels to map
- Added meeting proposals: agents propose a summary, decisions, action items and links that cite their passages, and people accept, edit or reject them on the **Summary and outcomes** tab
- Added a play button and click-to-jump on every transcript passage, with played, current and upcoming marks; follow mode and the arrow keys load the next page of passages
- Added undoing a transcript redaction, for instance administrators in a browser
- Added the issues and decisions that hold, or may hold, a passage's words to the redaction dialog
- Added linking issue keys of other projects by rule, on the rights of whoever wrote the transcript, and a note when an edit dropped a quote's span
- Added paging through all changes on the meeting History tab
- Added a version and sprint search and an end date for meetings longer than a day on the meeting form
- Added a notice on the series page for prepared meetings that fall off a changed series rule, with Edit and Delete
- Added series speaker memory over REST and MCP (`specivo_series_speakers`)
- Added recording storage quotas per project, an upload cap per user and across the instance, and a free-space check
- Added probing recordings again whose metadata check failed, gave up or was unavailable
- Added an end time, short blocks and 12-hour labels to the calendar's week hour grid
- Added pan buttons and a stacked table on narrow screens to the timeline
- Added refs for versions, sprints and recurring patterns to agenda items
- Added a confirmation after a date save reloads the page ("Dates saved: 3 issues moved."), read out by screen readers
- Added an administrator "sign out everywhere" for a person, and revoking a person's calendar feeds
- Added translations of the 0.21.0 strings in Spanish, French, Russian, Thai and Simplified Chinese, and the Simplified Chinese guide for 0.21.0

### Changed
- Changed the transcript import to take two confirmations, `force_links` and `force_redactions`, instead of `force`; a request that still sends `force` is refused with `422`
- Changed importing into a meeting with redactions to need an instance administrator signed in in a browser; API keys, agents and login tokens get `403` `transcript_redactions_forbidden`
- Changed `calendar_feeds_enabled` to change only through `PATCH /api/v1/admin/settings/calendar-feeds/` or the Calendar feeds card; the generic settings route refuses it with `422` `setting_managed_elsewhere`
- Changed calendar feeds to be revoked by password resets and changes, an email change, "sign out everywhere", deactivation and deprovisioning
- Changed session-only actions to refuse a login token sent as the session cookie; sign in again once after the upgrade
- Changed the bundled nginx to read `TRUSTED_PROXIES` and `TRUSTED_PROXY_HOPS`, and `/health/` to check the client's address
- Changed `celery-media` to run ffprobe under `prlimit`, Landlock and seccomp; a self-managed media worker needs ffprobe 6.0 or later, `prlimit` and libseccomp
- Changed the instance-wide recording upload cap to Specivo, counted after sign-in (`MEETING_MEDIA_MAX_CONCURRENT_UPLOADS_TOTAL`, default 20); the nginx cap becomes a backstop of 200
- Changed recording uploads to need a minimum rate over a sliding window and to end at an absolute deadline
- Changed re-uploads of bytes that crashed ffprobe to stay download only
- Changed the REST `quote_copies` of a redaction to list decisions too, with a `kind` per entry
- Changed timeline rows to carry their own assignee and version, and the timeline to say when it used the default window
- Changed the issue page to show one live notice for changes by others, and a field change to reload the whole page
- Changed the issue list's bulk date toolbar to show only with a selection
- Changed three default avatar colours to darker shades that hold 4.5:1 with their initials

### Fixed
- Fixed ICS feeds to stay fresh for cached and recurring events
- Fixed the calendar to render each item once and cap the week's lanes
- Fixed the Meetings sidebar entry to show on every project page
- Fixed single user preference keys to be written atomically
- Fixed contrast of muted text, faded rows and the tinted small buttons, and focus rings in forced colours
- Fixed the issue tabs to expose the open tab to assistive technology
- Fixed the agent session page's issue pickers and thread filter
- Fixed meeting series recurrence phrases to read as whole phrases in every language
- Fixed CSS classes that no stylesheet defined

### Security
- Bounded the CSRF form scan to the first 64 KiB of a body
- Refused request paths with control characters before any route matcher
- Rechecked a revoked browser session, the SSO key policy and a key's IP allowlist before storing a long upload
- Capped open recording streams and downloads per user, and keyed the nginx recording and MCP limits on the real client
- Bounded integer path ids, refused an unreadable timeline version filter, and tied a resolved scope to its reader
- Hid the inactive member marker in MCP `list_members` from readers who cannot list every user
- Bound session-only actions to the browser that signed in

### Internal
- 10 migrations (`0177` to `0180`, `0200`, `0201`, `0203` to `0205`); `0177` builds an index concurrently, the others are small
- Registered SQLAlchemy session listeners once, through one hook registry
- Refreshed the bundled AI model prices

## [0.20.0] - 2026-12-22

### Added
- Added keyword link suggestions, so projects without an embedding model get related-item suggestions too
- Added opt-in link suggestions across projects, behind an instance setting and a setting in each project
- Added readable cross-project link suggestions in the wiki editor
- Added a knowledge health page per project and a review banner on stale wiki pages
- Added a documentation suggestion when an issue is resolved without a page that documents it
- Added follow-ups on the decision page
- Added a search filter for several selected projects, in the web search and in MCP
- Added replacing the embedding model without downtime: a new model builds next to the active one, and search switches to it in one step (`EMBEDDING_RETIRED_DROP_AFTER_DAYS`)
- Added search impressions (`SEARCH_IMPRESSIONS_ENABLED`, `SEARCH_IMPRESSION_RETENTION_DAYS`, a `search_impressions` project setting) and an offline replay of logged queries (`make eval-search`)
- Added the evidence trail of an agent's write: what it searched and read before it changed an issue or a wiki page, in REST, MCP and the issue and wiki panels
- Added who really acted, quick filters, stable event ids and an export feed to the audit log
- Added audit rows for who starts a maintenance run and for each month the audit retention drops
- Added issue parent changes to the issue history
- Added deducting recoverable tax (VAT) from AI subscription spend
- Added translations of the 0.20.0 strings in Spanish, French, Russian, Thai and Simplified Chinese, and the Simplified Chinese guide for 0.20.0

### Changed
- Changed `celery-media` to its own image, `specivo/specivo:<version>-media`, the only one with `ffprobe`; refresh `docker-compose.yml` before upgrading (`SPECIVO_MEDIA_IMAGE` to override)
- Changed MCP parameters that name an item to one scheme (`ref`, `issue_ref`, `other_ref`), with no aliases for the old names
- Changed `specivo_show_issue` and `specivo_read_wiki` to print shorter answers: no lock version, times to the minute in the key owner's time zone, link lists capped at 8, and suggestions without scores
- Changed MCP suggestion lines to name the method (keyword or semantic) instead of a score
- Changed `specivo_setup_guide()` to cover concepts and workflows only (about 15 KB), and `tools/list` to drop the per-tool help pointer
- Changed MCP to refuse unknown tool arguments and to read times without a zone as UTC
- Changed nginx to allow at most 64 open `/mcp/` connections per client address (`429` past it)
- Changed deleting an embedding model to be called a drop: new status route `.../{id}/drop/status/`, job and audit event names; removed `--reembed` and `?reembed=true`
- Changed external PostgreSQL support to start at version 15 again
- Changed transcript redaction, purging and reading what a redaction hid to need a browser session; login tokens and API keys are refused
- Changed link graph date windows to date existing text links by their source (issue creation, comment or first wiki version)
- Changed AI usage storage to monthly partitions

### Fixed
- Fixed status and tracker edits in a workflow with no transitions, and checked tracker changes against the destination tracker's transitions
- Fixed recurring generation to recheck the template workflow and to skip occurrences while the project's issue tracking is off
- Fixed issue tracking switched off to hide a project's issues from administrators in history, time and AI usage
- Fixed moving or renaming a project to match its subtree exactly, and moving it under another root to narrow its tree-shared versions
- Fixed a shared version that other projects' issues use from being deleted
- Fixed refused project keys to be named as the caller wrote them, also in a hidden project's `404`
- Fixed unique commit prefixes and compatible abbreviations to resolve as commit refs
- Fixed a decision source that the editor cannot open from being replaced or cleared; a source that is gone for everyone can still be replaced
- Fixed large reads in the link graph, the timeline, the wiki sidebar and candidate searches to stay bounded
- Fixed an MCP event stream to close once its key is no longer usable

### Security
- Stopped an API key from widening the workflow of a role its account or its person's agents hold, writing field rules on such a role, or removing the last workflow transition
- Bound the similar issues lookup to the agent's person's right to add issues
- Bounded secret checks and constrained redirect destinations
- Refused a held-back administrator agent's schema discovery with an audit row, and wrote one audit row per project-reach refusal

### Removed
- Removed the unmounted kill switch and the `KILL_TOKEN` setting; delete the line from `.env` (a value left there is ignored)

### Internal
- 16 migrations (`0161` to `0176`); `0166` rewrites the audit log once and needs free disk about its size, `0168` copies AI usage into partitions, and `0174` rewrites stored text links under an exclusive lock, so plan downtime
- Reported cognitive complexity with complexipy and ran serial tests in their own pass
- Refreshed the bundled AI model prices

## [0.19.0] - 2026-12-18

### Added
- Added PostgreSQL settings profiles for the bundled database (`DB_PROFILE` small, medium, large or none, with `DB_SHM_SIZE`) and a configurable connection pool (`DB_POOL_SIZE`, `DB_MAX_OVERFLOW`)
- Added a statement timeout per request class (read, write, report, health, anonymous) and Celery soft and hard time limits per task family
- Added resumable maintenance jobs for corpus-wide work (embedding, search and link rebuilds), with their progress and resume point on the admin pages
- Added the `make issue-trees` command to check and repair sub-task trees
- Added taking over a recurring series from its page, with a notification and an audit entry
- Added a list of an agent's issues that its person cannot see, with a way to unassign them
- Added a nightly purge of agent work activity older than `AGENT_ACTIVITY_RETENTION_DAYS` (400 by default) and of the credential audit trail older than `CREDENTIAL_AUDIT_RETENTION_MONTHS` (24 by default); `0` keeps everything
- Added a scale benchmark for the database hot paths in `bench/`

### Changed
- Changed the minimum database to PostgreSQL 18; 0.19.0 refuses to start on an older server
- Changed the upgrade to need a full stop first (`docker compose down`): the old and new versions must not run side by side
- Changed search queries to be embedded by `celery-embeddings`; the `api` no longer loads the embedding model and needs about 300 MB, and `backfill_embeddings` runs in `celery-embeddings`
- Changed issue lists over REST and MCP to page with `cursor`/`next_cursor`; an `offset` above 1,000 is refused, and counts stop at 1,000 with `total_is_lower_bound`
- Changed search, the audit log and issue lists to cap their counts at "1000+"
- Changed the audit log page and API to read the last 7 days by default (`after` or `all_time=true` for more), with a new `has_more` field
- Changed the wiki history list to leave out each version's text unless `include_text=true` is passed
- Changed deleting an embedding model to answer `202` and retire the model in the background
- Changed a request past its time limit to answer `503` with `statement_timeout`, and a full Redis pool to answer `503` with `service_busy`
- Changed MCP to limit running tool calls per key, per user and per process, with a busy error to retry on
- Changed the ai-usage ingest to refuse work activity older than its retention with `expired` (ai-usage-reporter 0.10.2 settles these)
- Changed system-wide version sharing to require an instance administrator
- Changed attachments to be deleted with their project, and the nightly sweep to move unreferenced files to a 14-day trash, with a brake on unusual deletes (`ATTACHMENT_FILE_SWEEP`, `ATTACHMENT_SWEEP_TRASH_DAYS`)

### Fixed
- Fixed search, the link graph, the dashboard feed, autocomplete, issue lists, the timeline, wiki pages and AI spend reports for large instances (indexes, capped reads and summary tables)
- Fixed semantic search to filter by project inside the index scan, and to stop returning trashed wiki pages
- Fixed moving an issue to the top level, which carried its later siblings along, and renumbering that changed `updated_at`
- Fixed a wiki save that did not move `updated_at` or `lock_version`; a lost save race now answers `409`
- Fixed the search indexer to re-embed only the chunks whose text changed
- Fixed lock waits leaking from the admin dashboard and audit counting into the rest of the request
- Fixed workflow rules on create, move, recurring templates and every other write path
- Fixed live boards to resume after touch gestures and when focus leaves

### Security
- Bound an agent's reads, project reach and searches to the person it works for, and closed privilege gaps of API keys and administrator agents
- Checked `attachment:`, `commit:` and `pr:` refs for visibility, and applied one wiki file rule to downloads, the link graph and search
- Held MCP audit rows on every tool call, capped MCP request bodies and checked the key before a body is read
- Made broad exception handlers on authentication paths fail closed, and isolated audit writes from the request
- Sealed the credential broker's secrets in a write-only field, refused secrets in its settings and scopes, and kept and audited credential history
- Sealed query embedding requests sent through Valkey, and redacted row details in worker and migration logs

### Internal
- 23 migrations (`0138` to `0160`): new indexes, `ai_usage_daily`, `maintenance_jobs`, `chunk_embeddings.project_id`, conversation partitions and credential history; several lock tables during the upgrade
- Bound id sets that grow with the data as one array parameter, and moved locks to namespaced two-key advisory locks
- Refreshed the bundled AI model prices
- Changed the README to describe planning, meetings and knowledge from 0.18.0, with the new cover
- Updated `minimatch`, an ESLint dependency used only at build time, to 11.0.10 (GHSA-3924-r96c-gp9w)

## [0.18.0] - 2026-12-10

### Added
- Added meetings: import transcripts (VTT, SRT, WhisperX, plain text, JSON), map speakers to users and external participants, and read the transcript beside the recording
- Added meeting recordings with range playback, download, a retention period, and duration and codecs read by ffprobe in a new isolated `celery-media` worker
- Added transcript review with a player bar, verification of passages, an edit history and redaction, with a hard purge of redacted text for administrators
- Added passage links to issues and wiki pages, issues created from passages, quotes of meetings on issues and pages, and excerpts as citable selections of passages
- Added meeting series on the recurrence engine, with the next meetings, prepare and cancel, and speaker memory per series
- Added a decision log with numbering, supersede, deciders and links, recorded from issues, comments, wiki pages and meeting passages
- Added a curated project glossary beside the extracted concepts, with deterministic term matching in issues, wiki pages and transcripts
- Added the context pack, a ranked neighbourhood of an issue, page or decision within a token budget (panel on issue and wiki pages, `specivo_context_pack`)
- Added link provenance (who recorded a link and for whom), typed links added and removed directly (`specivo_link`, Links block), date windows on graph reads, and opt-in people edges with a who-knows query
- Added knowledge health rules with dismissals over REST and MCP
- Added cross-project wiki links with `[[KEY:Page]]` and `wiki:KEY/slug` mentions
- Added calendar pages (agenda, week and month) for My calendar and the project calendar, with issues, meetings, series and overdue and at-risk markers
- Added personal ICS calendar feeds behind revocable secret-token URLs, managed under My account
- Added a project timeline drawn with ECharts, with dependencies and markers, and rescheduling by dragging, from the keyboard or with a date form
- Added date cascades along `precedes` relations, with a reschedule preview on the issue page and in bulk edit, over REST and MCP
- Added the agenda endpoint and the `specivo_agenda` tool, and a meetings MCP toolset (list, show, transcript read and import, speakers, passage edit and link)
- Added deactivation and reactivation of the credential broker's external systems

### Changed
- Changed the default stack: the new `celery-media` service needs `MEDIA_VALKEY_PASSWORD` in `.env` (run `make configure` again or add one) and the new `docker-compose.yml`; the image now includes `ffmpeg` and is about 585 MB larger
- Changed agents to be held to the rights of the person they work for on every write: issues, comments, wiki pages, time and AI usage entries, recurring patterns, project setup and admin writes, repositories and webhooks
- Changed an administrator agent of a non-admin person to lose its admin rights, and API keys so they cannot change who an agent works for or the rights of their own account's roles
- Changed issue create and update to check the assignee, and the workflow of the person an agent acts for
- Changed the link graph, context pack, glossary, decisions and knowledge reports to leave out issues of projects with issue tracking switched off, and wiki reads and search to honour a switched-off wiki
- Changed recorded-by and on-behalf-of names to follow the user directory: hidden users show as "a person"
- Changed issue pickers to search from two letters on
- Changed the design tokens to WCAG AA contrast and headings to DM Sans

### Fixed
- Fixed relation history written with the type turned round for `follows`, `blocked`, `duplicated` and `copied_from` relations since 0.14.0 (migration `0107` corrects it)
- Fixed leaks of hidden items through counts, notifications, search, path search caps, the reschedule preview, recurring patterns and occurrences, calendar feeds and meeting series
- Fixed private recurring patterns being listed to every member who may view issues
- Fixed editing a decision's deciders dropping the deciders the editor cannot see

### Security
- Signed the images, an SBOM (CycloneDX) and the offline bundle with cosign from this release on; older releases have none, so a failed check on an older version is not tampering (see `docs/deployment.md`)
- Throttled and audited refused credentials and on-behalf-of refusals, and redacted calendar feed tokens in app and nginx logs

### Internal
- Added the `conv` schema with partitioned passages behind an enforced boundary, vector storage per embedding model, BIGINT keys on journals and search chunks, and migrations `0103` to `0137`
- Pinned CI actions by commit SHA, released by digest with a scan before and after the push, and added `make complexity-diff`
- Refreshed the bundled AI model prices, and translated the new strings and guide pages into Chinese and the new strings into Spanish, French, Russian and Thai

## [0.17.0] - 2026-12-01

### Added
- Added support for PostgreSQL 19 next to 18: both are tested, 15 to 17 may work with a warning at start, and older majors are refused
- Added a database check before every migration and as `python -m specivo.cli.db_check`, covering the PostgreSQL major, pgvector 0.8 or later, and the `pg_trgm`, `btree_gist` and `ltree` extensions
- Added PostgreSQL and pgvector versions, with any check finding, to the admin dashboard
- Added `scripts/pg-upgrade.sh`, which moves the bundled database to a newer PostgreSQL major by dump and restore, checks row counts, switches `SPECIVO_PG_IMAGE` and rebuilds the search index
- Added `SPECIVO_PG_IMAGE` to choose the bundled PostgreSQL image (`pgvector/pgvector:pg19` or `:pg18`)
- Added running on your own PostgreSQL without the bundled database: `make configure` turns the bundled `db` and `valkey` services off, and the guide covers roles, TLS, poolers, managed services and upgrades
- Added paging and an issue filter to the Issues, Subagents, AI usage and "On the agent's machine" sections of the agent session page
- Added estimated, original and remaining hours to `specivo_create_issue` and `specivo_update_issue`, and estimates, spent hours and listing totals to the MCP issue listings and `specivo_show_issue`

### Changed
- Changed the bundled database to PostgreSQL 19: an existing bundled install on 18 stops at start until it runs `scripts/pg-upgrade.sh --from pgvector/pgvector:pg18 pgvector/pgvector:pg19` or sets `SPECIVO_PG_IMAGE=pgvector/pgvector:pg18` in `.env`
- Changed the `db` service to refuse to start when its data directory holds another PostgreSQL major, instead of creating an empty database
- Changed `DATABASE_URL` to accept `postgresql://` and libpq's `sslmode=`; libpq TLS file options in the URL are refused with the `PGSSL*` variable to set instead
- Changed REST `PATCH` on an issue so that an explicit `null` estimate clears it; an omitted estimate stays as it was

### Internal
- Ran CI on PostgreSQL 18 and 19 (checks are now named per major), added compose smoke tests for the PostgreSQL upgrade and an external database, and fixed a flaky attachment drop-zone E2E test
- Translated the new strings and guide pages into Chinese, and the new strings into Spanish, French, Russian and Thai
- Updated `cross-spawn`, an ESLint dependency used only at build time, to 7.1.2 (GHSA-ghv9-86vm-4v8m, Windows only)

## [0.16.0] - 2026-11-30

### Added
- Added in-app notifications: a header bell with a live unread badge, a notifications page with kind filters, read and done states and bulk actions, per-project preferences, and coalesced e-mail
- Added live updates over WebSockets: boards move cards when issues change, and an open issue page shows new activity and field changes without a reload
- Added drag and drop of issue cards between board lanes, with each lane paged in place
- Added the `specivo_notifications` MCP tool, so agents see what needs their attention
- Added file attachments on issue comments, with image thumbnails under the comment
- Added measured agent time: the ai-usage reporter sends active time, and Specivo shows agent time and wall clock on the issue, the agent session page, the dashboard, AI spend reports, REST and `specivo_show_issue`
- Added the agent's local work activity (tool runs, files, tests, commands) to the issue Agents tab and the agent session page, through a new activity ingest endpoint
- Added subagents as agent sessions of their own: a session tree per agent run, nested subagents, links to every issue a session worked on, and per-subagent time, tokens and cost with reporter 0.10.0
- Added Specivo steps per subagent, with a thread filter and honest labels for steps that cannot be assigned
- Added the agent session tree over REST and `specivo_agent_session op=list` for an issue or a project (project managers)
- Added a source on time entries (manual, API, MCP, import) and kept agents' own logged hours out of people's spent hours
- Added an audit row for every REST request made with an API key or token
- Added audit log filters by event type, user and project, and links from an account's last login and last API call to its activity
- Added an "API clients" view of plain API-key use on the agent sessions page, for project managers
- Added page numbers in list URLs, a Show page-size choice, and a remembered List/Board choice on the issue list
- Added changing a service account's e-mail address for admins
- Added guide pages for notifications, live updates and the board, in English and Chinese

### Changed
- Changed the bundled cache server from Redis to Valkey 9 (BSD-3, same protocol); the compose service is now `valkey`, `REDIS_URL` keeps its name, and the cache starts empty after the upgrade
- Changed `.env` to the only settings file: `.env.local` is no longer read, so move its settings into `.env`
- Changed the stack to require `SECRET_KEY`, `POSTGRES_PASSWORD` and `VALKEY_PASSWORD` in `.env` (`make configure` generates them); the app refuses short, placeholder or published secrets and weak passwords for the bundled services
- Changed the reverse proxy setup: live updates need the `/ws/` WebSocket block, and two proxies in a row need `TRUSTED_PROXY_HOPS=2`
- Changed the image to Python 3.14, and Celery, kombu and redis-py to their current versions
- Changed agent sessions: reporter pushes and plain API clients no longer open sessions, and usage is tied to a session only by its client session id or issue marks, no longer by overlapping time
- Changed an unattended run that created one issue and marked none to record its usage on that issue
- Changed notifications to a new model: notifications and preferences from earlier versions are removed on upgrade, and status e-mail on watched issues is off by default
- Changed web lists to a `page` parameter instead of offset and limit
- Refreshed the bundled AI model prices and priced OpenCode Zen and Go usage at the model owner's list price

### Fixed
- Fixed the issue page announcing new updates after every reconnect when nothing had changed
- Fixed MCP calls without a transport session id joining the REST session of the same API key
- Fixed the API worker running out of memory when an agent declared a session id on a large account
- Fixed password reset tokens being accepted for service accounts
- Fixed `make configure` writing `CORS_ORIGINS` in a form the app could not start with
- Fixed version pickers ordered by due date instead of version number
- Fixed long metadata lists overflowing; they show ten values and a Show all button

### Security
- Removed the built-in default `SECRET_KEY` and the fixed default passwords for the bundled PostgreSQL and Valkey; Valkey now requires a password
- Added a strength check for `KILL_TOKEN`
- Tightened what agent sessions, subagents and the Agents tab show to readers who see only part of a session tree

### Internal
- Added migrations 0092 to 0102: notifications, journal indexes, time entry source, active time, work activity, agent session kinds, the agent sessions read model and its steps, thread fields and the created-issue attribution method
- Added the commands `python -m specivo.cli.rebuild_agent_sessions`, `python -m specivo.cli.backfill_time_entry_source` and `python -m specivo.cli.attribute_unattended_usage`; the agent sessions rebuild also runs by itself after the upgrade
- Added the setting `NOTIFICATION_RETENTION_DAYS` and the `REALTIME_*` settings
- Bounded the DEBUG SQL profiler and loaded issue page tabs only when opened

## [0.15.0] - 2026-11-26

### Added
- Added a link graph view: a Graph tab on issues, a Graph section on wiki pages and a project Graph page, with link-type filters, zoom buttons and a keyboard-readable item list
- Added suggested links ("Possibly related") between issues and wiki pages whose content is close but not linked, with previews, accept (as a relation or a typed link) and dismiss in the web UI, REST and the `specivo_link_suggestion` MCP tool
- Added the `similar_links_threshold` project setting (a pair must be clearly closer than two typical items of the project; projects with fewer than 10 embedded issues and pages get none) and `python -m specivo.cli.similar_links` to compute suggestions at once
- Added optional concept extraction with the project's own OpenAI-compatible AI provider (local models work), shown as concept nodes in the link graph behind an off-by-default filter
- Added AI billing accounts (gateways, company plans, personal subscriptions and keys) with the payer (employer or employee), resolved when usage arrives, with a project payer default and a manual override per entry
- Added AI spend reports by payer, billing account and route, with an organization scope and reimbursable totals
- Added company seat plans with dated members and per-seat fee shares
- Added monthly AI reimbursement claims with an approval flow and CSV export
- Added monthly AI spend budgets with threshold alerts per billing account and payer
- Added "Works for" on agent service accounts, so an agent's AI usage is billed through the person it works for
- Added the Hermes Agent integration: signed Hermes receivers (`/my/hermes-receivers/`) that turn Hermes sessions, tool calls, approvals and subagents into agent sessions; the plugin itself is a separate repository
- Added an agent sessions page with a per-tool-call audit timeline, paged in place, and an Agents tab on the issue with steps, approvals and cost per session
- Added external session ids, client type and parent session to agent sessions, and one agent session per client conversation on a shared MCP connection
- Added agents' sessions and an "Assigned to agents" list to the dashboard, and an agent badge on assignees
- Added an instance-wide Time Entries page with project, user and issue filters
- Added MCP toolsets chosen per connection with `?toolsets=` (`core`, `planning`, `recurring`, `admin`, `ai-spend` or `all`)
- Added read-only, destructive and idempotent hints to every MCP tool
- Added an idempotency key and `started_at`/`ended_at` to `specivo_log_ai_usage`, and the parent session, unattended flag, agent profile, route and billing account fields to the AI usage contract
- Added pricing of gateway and Nous usage through model-id spelling variants
- Added guide pages for Hermes events and AI billing accounts, in English and Chinese

### Changed
- Changed an MCP connection to load only the `core` toolset unless its URL asks for more; add `?toolsets=all` to keep every tool
- Changed MCP tools to short descriptions with the full help on request (`specivo_setup_guide(tool=...)`) and lean schemas without output schemas
- Changed REST calls marked as background housekeeping to open no agent session

### Fixed
- Fixed the wiki trash never being purged; pages are now removed daily after `WIKI_TRASH_RETENTION_DAYS` (default 90)
- Fixed the dashboard counting ended agent sessions as active
- Fixed broken issue links and user ids in the time entry filters

### Internal
- Added migrations 0075 to 0091: agent session ids and audit, billing accounts, payer and route, Hermes receivers, reimbursement claims, seat plans, budgets, suggested links, concept extraction and works-for
- Added the beat tasks `purge-wiki-trash` (daily), `check-ai-spend-budgets` (hourly), `sweep-similar-links` and `sweep-concept-extraction` (nightly), and the settings `HERMES_EVENT_RATE_LIMIT_PER_MINUTE` and `HERMES_EVENT_MAX_BODY_BYTES`
- Added an MCP evaluation harness for full against short tool descriptions
- Updated ESLint to 10.15.0 for the fixed minimatch (dev dependency)

## [0.14.0] - 2026-11-23

### Added
- Added a role editor under Administration → Roles: create, copy, rename, reorder and delete roles, choose their permissions in plain-language groups with dependencies ticked automatically, a Full access switch, and a "Who can do what" matrix
- Added the admin roles REST API at `/api/v1/admin/roles/`, with a permission catalogue and optimistic locking
- Added role created, changed and deleted events to the security audit log
- Added deleting wiki pages from the web UI, with a choice to keep or trash their subpages, and a Trash link to restore them
- Added tags, metadata values, versions, sprints and assignees as link graph nodes
- Added graph-aware retrieval for agents: one-hop context in search results, the shortest path between two items, node filters and a compact output in `specivo_get_links`
- Added a project setting for which metadata keys become link graph nodes
- Added an hourly backfill that rebuilds the link graph of projects never fully rebuilt, and the last rebuild time on the project's link graph card
- Added AI spend and time per release and per sprint: release and sprint grouping in the AI spend reports, and AI spend cards on version and sprint pages
- Added the number of AI usage entries to the issue's AI usage tab
- Added guide pages for roles and permissions and the link graph tools, in English and Chinese

### Changed
- Changed the Developer role to create and edit wiki pages; an existing Developer role gets this only if it still has its original permissions
- Changed startup seeding to create the default roles and workflow transitions only on a new database, so role and workflow edits survive restarts
- Changed `STEALTH_PREFIX` to cover the whole web UI, redirects and rendered links; it is now validated, and an invalid value stops startup
- Changed the bundled nginx config into a template that applies its static, health and MCP rules under `STEALTH_PREFIX`; set the prefix in `.env` without a trailing slash
- Changed deleting a project to instance admins only, audited, and refused while it has subprojects
- Changed deleting an issue with subtasks to be refused instead of deleting the subtasks
- Changed MCP tool refusals to be returned as tool errors instead of "Error: ..." strings
- Changed agent sessions to start one per MCP connection instead of one per API key
- Changed role visibility to be edited on the role page; the old roles form route is gone

### Fixed
- Fixed issue references in parentheses not being linked or indexed in the link graph
- Fixed `specivo_get_links` listing edges twice, reporting truncation when nothing was cut, and leaving relations and hierarchy out of `direction="in"`
- Fixed the issue form landing on a 404 and login redirects losing the page
- Fixed MCP edits missing the history, notifications and audit entries that REST edits get
- Fixed wiki section tools ignoring code fences, and repeated restores and parent cycles in the wiki
- Fixed issue list and search errors on dates and saved filters, unstable paging and wrong hybrid counts
- Fixed AI usage entries staying behind when an issue moves to another project
- Fixed recurring task generation stopping after a failed pattern, mail retries on permanent failures, and beat locks using the wrong Redis
- Fixed importer data loss for time logged against retired activities, placeholder rewrites outside the run, and very long phases

### Security
- Fixed stored XSS through attachment file names on the issue Attachments tab
- Fixed description versions, journals and wiki-page ids not being scoped to the issue or project in the URL
- Fixed changing tags without edit permission on issues and wiki pages
- Fixed an issue's parent and category being settable outside its project or the caller's access
- Fixed MCP tools and project admin routes revealing private project keys to non-members
- Fixed CSRF checks being skipped for cookie requests that carried an API key or Authorization header
- Fixed error responses missing security headers
- Fixed watcher lists showing email addresses, and private notes ignoring View private notes
- Fixed a refused bulk update writing part of its changes without a journal
- Fixed MCP sessions opening before the key was checked, and hardened the importer's file and string handling
- Fixed a hand-entered commit SHA revealing a commit linked only to issues the reader cannot see
- Updated `dnspython` to 2.9.2 (excessive memory and CPU use) and `opentelemetry-api` to 1.45.2 (denial of service through `traceparent` parsing)

### Internal
- Added migrations 0071 (link graph rebuild time), 0072 (role system keys, role lock version, Developer wiki editing) and 0073 (Automation role listed last)
- Added ratcheting code quality gates, mypy and ESLint to CI, and split the most complex functions

## [0.13.0] - 2026-11-08

### Added
- Added AI usage tracking: entries per person, project and issue, logged by hand, over the REST API and MCP, or sent by the open-source `ai-usage` reporter from Claude Code, Codex, Gemini CLI and OpenCode
- Added automatic attribution of reported usage to the issue the agent worked on, from its own Specivo calls, commits, branch names or the repository; long sessions are split per issue
- Added AI spend reports for projects and the whole instance, with seat cost spread over usage, API-equivalent value, currency conversion, charts and CSV
- Added a drill-down from company to project, person, feature and sessions, and a "Spend by person" view, to the AI spend reports
- Added an AI usage tab on issues showing what the feature cost, sub-issues included, by person, tool, model and over time, with its sessions
- Added My AI usage with charts of value, spend, tokens and subscription leverage
- Added AI model prices with a price history, cache and long-context rates, a bundled list from LiteLLM, past periods and recompute of logged usage
- Added personal AI subscriptions with plan presets, used to price subscription usage, also over MCP with `specivo_ai_subscriptions`
- Added currencies with a reporting currency, exchange rates with an optional ECB feed, and billing rates in any currency
- Added the MCP tools `specivo_log_ai_usage`, `specivo_ai_usage` and `specivo_ai_usage_report`; agents mark the issue they work on when they create or resume it
- Added a redesigned dashboard with a needs-attention row, agents working now, AI spend and agent time, and grouped activity
- Added CI runs, deployments, tags, releases and reviews to the issue's Development tab, with a summary, a timeline, detach and move, `Ignore KEY-N` and the `specivo_issue_development` MCP tool
- Added the full security audit log on every install, with an admin viewer, an API and monthly retention
- Added API keys limited to chosen projects on every install, with a project picker in the key forms
- Added similar-issue suggestions while typing a new issue's subject, with Mark as duplicate
- Added a stored link graph: "Mentioned in" on issues, "Linked from" on wiki pages, a rebuild card per project and the `specivo_get_links` MCP tool
- Added the original ticket numbers of imported issues: shown on the issue, searchable, and redirected from `/imported/...`
- Added self-service email change with a confirmation link to the new address
- Added original and remaining estimates on issues, in the API and over MCP
- Added hybrid search for anonymous visitors, per-address search limits and a friendly rate-limit page
- Added opt-in search engine indexing of public projects, with robots headers, a generated robots.txt and a sitemap
- Added assignee, tag and release filters to the issue list and to the `specivo_list_issues` MCP tool
- Added notification emails in each recipient's language, emails for @mentions and links to the issue or comment
- Added filling the repository form from a pasted URL, and changing an integration's provider later
- Added sprint start and completion to the history of affected issues and to the audit log
- Added links for bare URLs in wiki pages, issues and comments
- Added a warning on the repository, SSO and SCIM pages and at startup when `APP_URL` is unset or local
- Added guide pages for AI usage, spend reports, model prices, subscriptions, currencies, exchange rates, the audit log and your profile, in English and Chinese

### Changed
- Changed metadata saves to be validated against schemas and to enforce workflow field rules, judging only what a save changes; after upgrading, run `python -m specivo.cli.admin metadata-check` in the api container and fix what it lists
- Changed MCP sessions to survive client sleep and idle gaps (`MCP_SESSION_TTL_SECONDS`, `MCP_SESSION_IDLE_TIMEOUT_SECONDS`) and to answer 404 for gone sessions; reverse proxies need long read timeouts and no buffering on `/mcp/`
- Changed semantic search to drop results below a minimum similarity (`SEARCH_SEMANTIC_MIN_SIMILARITY`)
- Changed `Fixes KEY-1` commit commands to run when a known commit first reaches the default branch
- Changed completed sprints to be closed to new issues in every picker
- Changed the issue list's assignee and tag filters to search fields
- Changed Add Member to explain when nobody matches and to let administrators create the user in place
- Changed signed-out visitors on the home page to go to the project list when anonymous access is on
- Removed edition wording, the unused feature registry and placeholder admin pages; the 20-key API key limit is now a 500-key safety bound
- Added the settings `AUDIT_LOG_RETENTION_MONTHS`, `SEARCH_ENGINE_INDEXING`, `SEARCH_RATE_LIMIT_PER_MINUTE`, `SEARCH_RATE_LIMIT_ANONYMOUS_PER_MINUTE`, `SEARCH_QUERY_EMBEDDING_CACHE_SECONDS`, `AI_REPORT_RATE_LIMIT_PER_MINUTE`, `AI_REPORT_RATE_LIMIT_ADMIN_PER_MINUTE`, `AI_USAGE_CHART_CACHE_SECONDS`, `AI_USAGE_INGEST_RATE_LIMIT_PER_MINUTE` and `EXCHANGE_RATE_FEED_ALLOW_PRIVATE_NETWORKS`
- Changed the database requirements: the migrations create the PostgreSQL extensions `pg_trgm` and `btree_gist`, so an external database must allow them
- After upgrading, run `python -m specivo.cli.rebuild_links` once in the api container (`make rebuild-links` in a checkout) to fill in the links of existing issues and comments

### Fixed
- Fixed the legacy MCP SSE transport failing every call after a client stream reconnect
- Fixed a parent change ignoring the moved issue's own sub-tasks in the depth check
- Fixed a push to a branch named after an issue not recording the branch when the commit message also named the issue
- Fixed the Connect repository form showing a silently disabled button instead of what is missing
- Fixed a back-channel deprovision switching off SSO-only administrators' API keys, and sign-in holding a database connection while it asks the identity provider
- Fixed labelled `[[Page|Label]]` wiki links breaking inside Markdown tables
- Fixed mismatched heights of inputs, selects and buttons in form rows, and the cramped select arrow
- Fixed missing and wrong interface translations left as fuzzy or empty catalogue entries
- Fixed SCIM not saying how to map an email when it refuses a user without one

### Security
- Fixed API keys refused by the MCP endpoint not being recorded in the audit log

### Internal
- Database migrations 0052 to 0067: `pg_trgm`, imported ticket numbers, the link graph, email change, repository provider history, currencies, development activity, exchange rates, billing rates, AI model prices, AI tools and subscriptions, AI usage entries, agent sessions and AI usage attribution
- Replaced Observable Plot and D3 with Apache ECharts for the AI spend charts
- Kept the webhook delivery purge fast on large delivery logs, and ran one search reindex at a time per scope
- Removed the visual regression snapshot tests in favour of the structural responsive tests

## [0.12.0] - 2026-10-31

### Added
- Added repository integrations per project for GitHub, GitLab, Gitea and Forgejo: commits, branches and pull or merge requests link to the issues they mention
- Added a Development panel on the issue page and `GET /api/v1/issues/{ref}/development/` listing linked commits, branches and pull requests
- Added commit commands (`Fixes KEY-1` moves the issue, `KEY-1 @1h30m` logs time) and merge automation, both off by default per repository
- Added a "Copy branch name" button on the issue page with a per-project branch name format
- Added outgoing webhooks for issue and wiki events, with a settings tab, signed payloads, retries and a delivery log
- Added SCIM 2.0 provisioning per SSO provider: the identity provider creates, updates and deactivates accounts and groups
- Added SSO session checks at the identity provider: a person disabled, deleted or signed out there loses their Specivo session within minutes
- Added a back-channel logout action per SSO provider: end one session, all sessions, or also switch off the person's API keys
- Added Mermaid diagrams in wiki pages, issue descriptions, comments and the editor preview
- Added a working timer: start it on the issue page, see it tick in the header, stop and log it or discard it, also over MCP with `specivo_timer`
- Added `parent_ref` to the MCP issue tools and `tags` to `specivo_create_issue` and `specivo_create_wiki`; the setup guide now lists every tool, the tag workflow and Mermaid
- Added the user guide in Simplified Chinese, a Chinese README, and guide pages for repository integrations, outgoing webhooks, Gitea and Forgejo issue links, and SCIM
- Added the release image on the GitHub Container Registry as `ghcr.io/specivo/specivo`; set `SPECIVO_IMAGE` to pull from there

### Changed
- Replaced the global `/hooks/github` and `/hooks/gitlab` endpoints with per-repository URLs set up under the project's Repositories tab; reconnect each repository, including its pull or merge request events
- Changed notification emails to one stable subject per issue with threading headers, so mail clients group them; `SMTP_MESSAGE_ID_DOMAIN` sets the domain of the message ids
- Changed `POST /api/v1/timer/start/` to report a running timer it replaced, logged or discarded
- Changed the bundled `proxy` network to hand out automatic addresses only from `SPECIVO_PROXY_IP_RANGE`, so nginx always gets its fixed address
- Changed old issue references after a project key rename (`OLD-12`) to keep working everywhere; the issue page redirects to the current key
- Changed wide Mermaid diagrams to scroll sideways on phones

### Fixed
- Fixed time entries on issues the reader cannot see being listed and counted in totals, reports and billing
- Fixed notifications and emails reaching watchers and assignees who can no longer see the issue
- Fixed the bundled nginx failing to start because the api took its address
- Fixed missing and outdated interface translations in Chinese, Russian, French, Spanish and Thai
- Fixed moving an issue under a new parent when its subtree would then exceed the depth limit

### Security
- Fixed a hidden moved issue revealing its id in the not-found message

### Internal
- Database migrations 0044 to 0051: webhook outbox, repository integrations, pull requests, SSO session checks and SCIM
- Added a CI job that starts the default `docker-compose.yml` and checks nginx answers; catalogues are extracted sorted by file

## [0.11.0] - 2026-10-29

### Added
- Added import bundles (format 1.0): migration tools export a bundle, and `specivo import` validates, dry-runs and loads it
- Added project-by-project imports: relations, issue parents and text references between bundles resolve through a links file once the other side is loaded
- Added `admin import-map pending`, `resolve-pending` and `purge` to inspect and finish references still waiting in a links file
- Added sprints, labels as tags, remaining estimates and custom field names to what a bundle can carry
- Added the standalone Jira migration tool (Cloud and Data Center) with its own documentation at specivo.io/docs/jira-migration-tool
- Added version sorting by version number, due date or status on the roadmap and the Versions settings tab, remembered per user, with a "Show completed versions" toggle
- Added file uploads and deletions to issue history as "File X added/deleted"
- Added `old_name`, `new_name` and `field_name` to journal details in the REST API, and `include_changes` to the MCP `specivo_list_comments` tool
- Added a `journal_id` to the response of `PATCH /issues/{ref}/` so uploads can join the edit's history entry

### Changed
- Removed the built-in Redmine importer, the `importers` extra and `make import-redmine`; use the standalone Redmine migration tool, which writes a bundle
- Changed API keys limited to some projects to apply that limit everywhere, REST and MCP; outside it a project reads as not found, and account and instance-wide actions are refused
- Changed adding a file to require the right to change the issue, wiki page or comment, and deleting someone else's file to require the right to manage that container's files
- Changed billing rates to require manage-project to change and view-time-entries to list
- Changed issue history to show names instead of ids for statuses, versions, categories, assignees, parents and custom fields, by what the reader may see
- Changed custom fields to show by their defined name everywhere, and user and version values by name
- Changed sprint "done" counts to use status categories instead of status names
- Changed `configure.py` to create `.env` and `.env.local` readable only by their owner; run it and `docker compose` as the same user
- Changed versions to sort by version number, so 0.2.0 comes before 0.10.0
- Removed the `mcp` key scope from the guide; core never enforced it

### Fixed
- Fixed private issues showing in sprint and version lists, MCP version and sprint issue lists, dashboard counts, velocity and autolinks for people who cannot see them
- Fixed history names, parent keys and relation changes revealing issues, projects and people the reader cannot see
- Fixed search revealing whether a private project exists, and semantic search snippets being shown without escaping
- Fixed redirects after sign-in, SSO and page-size changes so they always stay on this site
- Fixed `[[wiki links]]` and issue keys being rewritten inside code and raw HTML
- Fixed attachment history showing an id instead of the file name
- Fixed files dropped on the issue edit form being discarded on save
- Fixed bulk tag requests accepting unlimited names and issue ids, and a repeated issue id causing a server error
- Fixed agent token logs accepting another user's session
- Fixed recurring pattern pages linking generated issues to a missing page
- Fixed search pagination links breaking when the query contains `&`, `#` or `+`
- Fixed a request's changes being committed after its response was sent, so an immediate follow-up request could still read the old data; a failed commit now returns an error instead of a success

### Security
- Fixed an API key limited to some projects being able to create an unlimited key for itself
- Fixed anonymous visitors seeing the names of users outside the projects they can open
- Fixed saved filters being readable by id from another project

### Internal
- Moved the SSO test identity provider compose file to `tests/fixtures/sso/`; CI workflows now run with a read-only token
- No database migrations in this release; imports keep their pending references in a links file (format 2)

## [0.10.0] - 2026-10-28

### Added
- Added single sign-on with OpenID Connect: people sign in through Keycloak, authentik, Microsoft Entra ID or any OIDC provider, configured under Administration → Single sign-on
- Added several sign-in providers at once, each with a connection self-test and an encrypted client secret (or one read from a `SPECIVO_SSO_SECRET_*` variable)
- Added accounts created on first sign-in, connecting an existing account from Profile → Connected accounts, and auto-linking by verified email; all off by default
- Added mapping of identity provider groups to Specivo user groups and the admin flag, with required groups and an email domain allowlist per provider
- Added sign-out at the identity provider and back-channel logout, so a session ended at the provider also ends in Specivo
- Added login page options: provider buttons, hiding the password form, auto-redirect to one provider and password sign-in for admins only, with `?local=1` and `SSO_FORCE_LOCAL_LOGIN` as the way back in
- Added user deactivation and reactivation for admins; deactivating ends all sessions and turns off the user's API keys
- Added a sessions list under Preferences → Security showing how each session signed in
- Added audit events for sign-in, linking, group changes, logout and provider changes
- Added a single sign-on guide with setup pages for Keycloak, authentik and Microsoft Entra ID

### Changed
- Changed sign-out to a form; opening `/logout/` now asks first, and `POST /api/v1/auth/logout/` returns 200 with `end_session_url`
- Changed password resets by email, by an admin or from the CLI to end every session of the account; people who sign in only through SSO cannot reset a password by email
- Changed admin API keys to be refused for password resets, unlocking or reactivating users, creating people or admins, issuing keys for others and changing SSO settings
- Changed how the client address is read behind a proxy: only proxies in `TRUSTED_PROXIES` count, `TRUSTED_PROXY_HOPS` sets how many (default 1)
- Changed the bundled nginx to a fixed address on a new `proxy` network; set `SPECIVO_PROXY_SUBNET` and `SPECIVO_NGINX_IP` if `docker compose up` reports "Pool overlaps"
- Changed the bundled nginx access log to leave out query strings
- Removed the unused `github_id` and `google_id` user columns

### Fixed
- Fixed sign-out leaving the server-side session and the access token valid until they expired
- Fixed every client behind the bundled nginx sharing one rate-limit bucket

### Security
- Fixed requests that carried only the refresh cookie skipping the CSRF check
- Fixed a token refresh racing a session revocation and keeping the session alive

### Internal
- Added migrations 0041–0043: SSO providers, identities and group mappings, a stable session id on refresh tokens, and deactivation on access loss. Rotating `SECRET_KEY` now also requires re-entering SSO client secrets

## [0.9.0] - 2026-10-26

### Added
- Added `--import-passwords` to bring Redmine password hashes across and upgrade them to bcrypt on first sign-in; off by default, admins and LDAP accounts still reset
- Added password hasher plugins and `PASSWORD_HASHERS`, enabled per algorithm with `LEGACY_PASSWORD_ALGORITHMS`
- Added import source plugins; `python -m specivo.cli.import_data --source NAME` runs any of them
- Added import of Redmine anonymous and non-member access onto per-project public access, without turning on the instance switch
- Added role settings for seeing all users or only project members, and all time entries or only one's own
- Added a tracker option to make new issues private by default, and admin pages for roles and trackers
- Added search by issue key: `ACME-42` finds the issue and its mentions in every search mode, including old keys of moved issues
- Added links to any attachment by filename, such as `[spec](spec.pdf)` and `![chart](chart.png)`, in issues, comments, the preview and the wiki
- Added `python -m specivo.cli.download_model` to fetch the semantic search model at a pinned revision and check its SHA-256

### Changed
- Changed time tracking permissions to apply everywhere; with default roles, Reporter and Non member no longer see time entries, and Agent gets *View time entries*
- Changed content to be indexed on save, so keyword search finds new and edited content at once; embeddings follow from the worker
- Changed embedding jobs to run in a new `celery-embeddings` service that loads the model once; custom compose files need it, or `EMBEDDING_QUEUE=celery`
- Removed support for embedding models other than the bundled local one, and the endpoint for registering them
- Changed change password, sign out and session revocation to require a CSRF token when called with a session cookie
- Changed MCP to report unexpected tool errors as "Internal error while executing tool", cap request bodies at 4 MiB (HTTP 413) and report the Specivo version
- Changed Markdown fields to a 262,144-character limit; text too complex to render quickly is shown as plain text
- Changed relative times to stay relative for 24 hours instead of switching to "Yesterday" at midnight
- Removed `specivo.cli.import_redmine`; use `specivo.cli.import_data --source redmine` instead
- Changed the `make` targets for model download, backfill, reindex and import to work from the release bundle

### Fixed
- Fixed new comments not being found by search and edits not being re-indexed
- Fixed semantic search missing visible matches ranked behind hidden ones and scanning every embedding; it now uses a vector index
- Fixed deleted wiki pages still matching keyword search
- Fixed the search backfill reporting success without a model and skipping some attachments
- Fixed the release bundle's `configure.py` writing outside the bundle and the model download pointing to a missing release asset
- Fixed a misconfigured embedding model breaking indexing and search; semantic search now turns off instead
- Fixed remaining untranslated interface text, and dates not following the interface language
- Fixed keyword search returning short pages after the first one
- Fixed comments saved in the same moment appearing out of order
- Fixed large wiki pages showing as plain text on a busy server; render limits now use CPU time, tuned by `MARKDOWN_RENDER_DEADLINE_SECONDS`, `MARKDOWN_RENDER_REQUEST_BUDGET_SECONDS` and `MARKDOWN_RENDER_SPEED_FACTOR`

### Security
- Fixed attachments of issues a reader cannot open being downloadable by id and shown on wiki pages
- Fixed attachments of deleted wiki pages staying searchable
- Fixed crafted Markdown keeping a worker busy for minutes per view, and deeply nested lists causing errors
- Fixed text with many unclosed `<!--` taking minutes to index and show in search, and long search queries failing
- Fixed time entries being readable, loggable and editable without the matching permissions, and timers starting in any project
- Fixed shared versions of private projects not being filtered by access
- Fixed a very deep search offset making the database rank millions of rows
- Fixed indexing errors writing content to the logs
- Fixed app containers running as root; they now run as UID 10001, and custom compose files need the new one-shot `init-data` service
- Fixed MCP sessions being resumable with a different or revoked API key, and MCP tool errors exposing internal exception text

### Internal
- Added migrations 0033–0040: role and tracker visibility, issue-key search terms, comment search chunks and an HNSW vector index. Run a search reindex after upgrading (Administration → Settings)
- Upgraded all dependencies, including the MCP SDK 2.x, Pillow 13 and PyJWT 2.15, and added a Trivy image scan that blocks releases with fixable HIGH/CRITICAL vulnerabilities

## [0.8.0] - 2026-09-29

### Added
- Added user groups that hold project roles, managed under Admin → Groups; members get the group's roles and lose them when removed
- Added read-only access to public projects for visitors without an account, off by default and enabled per project plus an instance-wide switch
- Added visitor access to the project list, overview, issues, wiki and search in the browser and JSON API; MCP stays API-key only
- Added changing your own password from preferences; other sessions are signed out and wrong attempts are rate limited without locking the account
- Added an admin option to require a password change on next sign-in; API keys keep working and service accounts are exempt
- Added import of Redmine groups as Specivo groups holding their project roles, instead of per-person grants; name clashes get a suffix

### Changed
- Changed access to be decided by roles alone, with a new read-only built-in Non member role for signed-in non-members of public projects
- Changed custom roles without *View issues* to lose access to issues everywhere, including search, autocomplete and MCP
- Changed signed-in non-members of public projects to pass *View issues* checks for sprints, versions, recurring patterns, reactions and MCP issue tools
- Changed search to hide a public project's wiki pages from signed-in non-members, and private notes from everyone but administrators
- Changed opening a project's wiki to create its Home page only for readers who can manage the wiki
- Changed adding or removing issue relations to require *Manage issue relations* in REST and the web; Reporter, Non member and custom roles without it lose it
- Changed MCP `specivo_remove_relation` to remove only relations attached to the issue passed as `issue_ref`
- Changed project cards and the overview to count people with direct or group access; the admin projects table shows People and Groups

### Fixed
- Fixed messages, toasts, placeholders and relative times in 27 interactive components always showing in English
- Fixed untranslated groups administration, members tab, tags, issue moves, search indexing, password changes and computed fields in every locale

### Security
- Fixed issue autocomplete revealing keys and subjects of issues the user cannot open, including private issues
- Fixed search returning issue snippets and wiki pages to custom roles without the needed permissions
- Fixed private subprojects being listed on their parent project's overview
- Fixed the REST API letting anyone who could read two issues add or remove a relation without *Manage issue relations*

### Internal
- Added migrations 0028–0032: user groups, group memberships, `users.must_change_password`, a reserved `$anonymous` user, `projects.anonymous_permissions` and the Non member role. The upgrade stops if a login `$anonymous` exists
- Changed frontend bundles to be built in the Docker image or by `make frontend-build` instead of being committed

## [0.7.0] - 2026-09-08

### Added
- Added `import_redmine` to migrate projects, users, memberships, issues with full history, relations, watchers, custom fields, wiki revisions, attachments and time from Redmine
- Added reading Redmine's MySQL or PostgreSQL database and attachment files directly; a read-only database user and files mount are enough
- Added `--dry-run`, which runs the whole import and rolls it back, reporting derived project keys, inferred status categories and unsupported data
- Added `--project-key-map` and `--status-category-map` to correct derived project keys and status categories before the real run
- Added `--resume` to continue an interrupted import; a second run of a finished import creates nothing
- Added reporting of what cannot be imported: passwords, with logins listed for reset, groups, which become per-member role grants, and unsupported modules, fields and permissions

### Internal
- Added migration 0027: an `import_id_map` table recording which source record became which Specivo row
- Added a disposable Redmine 7.0.1 fixture (`docker-compose.redmine.yml`) with end-to-end import tests marked `redmine`

## [0.6.0] - 2026-08-27

### Added
- Added issue tags to MCP `show_issue` and `list_issues` output, fetched in one batched query, so agents no longer need a tag call per issue

## [0.5.0] - 2026-08-03

### Fixed
- Fixed project computed metadata being write-only; `GET /api/v1/projects/{key}/` now returns `computed_metadata` to users who may manage the project

### Added
- Added `computed_metadata` to `POST /api/v1/projects/` so a project can be created with computed metadata in one call
- Added a Computed Fields editor on the project settings Metadata tab for users who may manage the project

## [0.4.2] - 2026-07-26

### Fixed
- Fixed MCP clients hanging on connect after a server restart while another client held a long-lived event stream; present since 0.1.9

## [0.4.1] - 2026-07-25

### Fixed
- Fixed filtering issues by status name returning the unfiltered list; names now match case-insensitively and unknown values return an error

### Security
- Fixed outstanding dependency advisories by updating Pillow to 12.3.0, the MCP SDK to 1.28.1, pydantic-settings to 2.14.2 and esbuild to 0.25

### Internal
- Fixed test runs aborting on database deadlocks between workers and leaking registered features between tests

## [0.4.0] - 2026-06-24

### Added
- Added moving issues between projects from the sidebar, REST API and MCP; old keys still resolve and sub-task hierarchies must be detached first
- Added project-derived computed metadata, configured per project, filled in read-only on every issue and recomputed when an issue moves
- Added a `metadata` map to MCP `create_issue`

### Changed
- Changed `KEY-123` references to auto-link only when the issue exists; look-alike tokens stay plain text

### Fixed
- Fixed wiki pages whose title has no Latin letters or digits, such as Thai titles, getting an empty slug

### Security
- Fixed text with very many issue-reference tokens turning a page view into an oversized database lookup

## [0.3.0] - 2026-06-20

### Added
- Added per-project tags with optional colors for issues and wiki pages, managed in Project Settings → Tags
- Added tag filters in search with multi-select AND matching and autocomplete, plus MCP and API support for tags
- Added a per-project full-text search language setting in Project Settings, with a one-click reindex

### Fixed
- Fixed MCP sessions losing their initialization across an API restart
- Fixed Celery task database sessions leaking connections

## [0.2.1] - 2026-06-18

### Fixed
- Fixed recurring task generation and token cleanup erroring when a Redis lock was contended or lost

## [0.2.0] - 2026-06-18

### Added
- Added recurring tasks with RRULE patterns, a Celery beat generator, REST API, MCP tools and a create/edit page
- Added date macros such as `{{year}}`, `{{month}}` and `{{weekday}}` in recurring issue subjects and descriptions, localized to the workspace language
- Added a "Created from recurring pattern" activity entry linking each generated issue to its pattern
- Added filtering issues by metadata: array values link to a metadata-filtered search across all accessible projects
- Added translations for the remaining project, sprint and wiki interface text

### Changed
- Changed the workspace default language and timezone to save together from one button
- Changed metadata preset identifiers to be normalized and unique regardless of case

### Fixed
- Fixed the "Create preset" action failing silently; name and identifier now show inline errors
- Fixed recurring pattern form saving, the enable toggle, the Skip action, the detail layout and the list Name column

### Security
- Fixed outstanding dependency advisories by updating cryptography, idna, Mako, Pillow, Pygments, PyJWT, pytest, python-multipart, starlette and urllib3

## [0.1.10] - 2026-06-14

### Added
- Added Russian, Chinese, French, Spanish and Thai interface languages, with a workspace default and a per-user override
- Added a Markdown editor (EasyMDE) for issue descriptions and wiki pages, and a Markdown preview endpoint
- Added editing an issue's title and description together from one button
- Added MCP tools for metadata schemas, and filtering `list_issues` by metadata key=value

### Fixed
- Fixed the sidebar not filling long pages, and clipping in the project settings modal and add-member autocomplete
- Fixed workflow admin transition checkboxes not saving
- Fixed an intermittent 404 right after creating an issue
- Fixed metadata schema endpoints not being wired up and secured
- Fixed `specivo_metadata` accepting lossy numeric inputs
- Fixed Markdown editor refresh and toolbar issues
- Fixed stale browser caches by content-hashing CSS and JS filenames
- Fixed the issue activity feed not opening on the latest page
- Fixed Celery task registration with monthly partitioning

## [0.1.9] - 2026-04-19

### Added
- Added a dashboard with project stats, recent releases, wiki activity, paginated issues with sprints and an agent activity feed
- Added a sprint detail page with metrics and an issue list
- Added searchable version and sprint selects in the sidebar that still offer closed versions and completed sprints
- Added MCP session persistence in Redis with a sliding TTL, so clients survive API restarts
- Added MCP `specivo_list_comments`, comment counts in `show_issue`, a `get` op for `specivo_metadata` and a search `mode` defaulting to hybrid
- Added a Codex CLI option to the admin MCP configuration card
- Added support for project keys up to 128 characters, up from 12

### Fixed
- Fixed the activity log showing raw sprint and version IDs, and whole metadata instead of per-key diffs
- Fixed JWT refresh not happening silently on API endpoints
- Fixed unmatched routes not showing the styled 404 page
- Fixed the Codex MCP config not using native streamable HTTP

### Security
- Fixed the CSRF HMAC secret being a separate value; it is now derived from `settings.secret_key`

## [0.1.8] - 2026-04-12

### Added
- Added sprints: backlog page, sprint board, start and complete controls, velocity and burndown charts, sprint analytics and history
- Added custom metadata schemas per project or issue type, with a preset library, metadata on issue forms and an admin interface
- Added a kanban board view of the issue list with a status progress bar and per-column card limits
- Added version management: a version detail page with linked issues and progress, a sidebar version selector and CRUD in project settings
- Added wiki soft-delete with trash, restore and auto-purge
- Added issue relations of 9 types, with autocomplete and display on the issue page
- Added MCP tools for wiki sections, wiki delete, relations, sprints, versions, metadata, attachment upload and `whoami`, 38 tools in total
- Added `specivo_setup_guide()` returning the full agent configuration, and richer MCP tool descriptions
- Added short issue URLs: `/issue/KEY-123/` redirects to the full issue address
- Added wiki image paste, drag-and-drop upload, `[[wikilinks]]` in issues and comments, and auto-linked `KEY-123` references
- Added a "Current Sprint" sidebar link when a sprint is active
- Added a parent project selector and member role management to project settings
- Added a separate `manage_sprints` permission, independent of `manage_versions`

### Changed
- Changed project visibility to be membership-based with public and private projects, enforced by all API endpoints
- Changed the project key limit from 10 to 12 characters
- Changed timestamps to display in the user's timezone instead of UTC
- Changed roadmap progress to use status categories (backlog, active, done, closed) instead of `is_closed`
- Changed full-text search to tokenize underscores, so `wiki_page` and `wiki page` both match
- Changed the sidebar to fixed positioning with distinct icons, and wide tables to scroll horizontally
- Changed the issue page to run about 15 SQL queries instead of 39

### Fixed
- Fixed the sidebar and kanban layout breaking on long pages, wide code blocks and large images
- Fixed wiki inline images with bare filenames not rendering
- Fixed wrong open/closed counts and hard-to-read avatar initials in the project list
- Fixed the member autocomplete popup style in project settings
- Fixed missing description diffs by storing the initial version on issue creation
- Fixed a new project not being visible after reloading the creation page
- Fixed MCP `update_issue` ignoring `done_ratio`
- Fixed wiki search result links missing a trailing slash
- Fixed Markdown tables having no cell padding
- Fixed SQL wildcards `%` and `_` not being escaped in autocomplete
- Fixed API errors showing raw JSON instead of styled error pages
- Fixed wiki chunking splitting fenced code blocks

### Security
- Fixed forms, fetch and htmx requests lacking CSRF protection; a double-submit cookie now covers them
- Fixed XSS in search snippets
- Fixed attachment download Content-Disposition headers to follow RFC 5987
- Fixed the sprint edit page missing an authorization check
- Fixed wiki restore cascading with soft-delete `deleted_by_id` tracking
- Fixed notification text being rendered with `text | safe` instead of the escaped `title`
- Fixed password resets not being audit logged
- Fixed attachments having no SHA-256 content hash or project-wide unique filenames; collisions are now auto-renamed

### Performance
- Added composite indexes on query-heavy tables and per-request caching of permission checks
- Changed project lookup with alias fallback to a single LEFT JOIN

## [0.1.7] - 2026-04-05

### Added
- Added Streamable HTTP and SSE transports for MCP in place of stdio, for remote agents
- Added 7 MCP tools: create_wiki, list_lookups, list_members, log_time and list/create/update versions, 18 in total
- Added project-scoped permission checks on every MCP tool call
- Added MCP audit events per tool, tagged `source: "mcp"`
- Added an admin user detail page with API key management and service accounts
- Added `PASSWORD_MIN_LENGTH` (default 8, minimum 6)

### Changed
- Changed MCP transport auth to check key format only, with real auth per tool call so key revocation takes effect at once
- Changed API key auth, permission checks and project alias lookup to use fewer queries
- Changed the debug footer to show the git commit hash

### Fixed
- Fixed an IDOR in MCP version updates; version ownership is now checked against the project
- Fixed service account creation failing with 422
- Fixed form errors missing field names and multiline messages
- Fixed user creation accepting `is_admin`; admins can only be promoted via the CLI
- Fixed search failing with a TypeError when the embedding model is missing

### Security
- Fixed the per-request role cache not being cleared between requests, which could leak permissions
- Fixed duplicate role assignments with a unique constraint on `member_roles(member_id, role_id)`

### Performance
- Added indexes on `security_audit_logs` and `refresh_tokens.expires_at`
- Removed a duplicate database round-trip on every MCP tool call

## [0.1.6] - 2026-04-05

### Added
- Added a redesigned issue page with threaded comments, reactions, resolve, description versions with diffs, estimated hours, watchers and relations
- Added wiki Home pages, a table of contents, `[[Page Name]]` wikilinks, page hierarchy with a tree picker and inline rename
- Added hybrid search as the default, filter tabs with counts, highlighted snippets, comment and attachment search, and a header search box
- Added the local multilingual-e5-small embedding model via ONNX, `make download-model` and a backfill CLI for embeddings
- Added an admin panel with stats, user and project management, settings, email configuration with test delivery and a workflow viewer
- Added profile settings for display name, avatar color or photo, language and timezone
- Added silent JWT refresh, Remember Me and password reset by email
- Added a project creation modal with generated identifier and key, color, parent project and modules
- Added notifications with email delivery through Celery and WebSocket support
- Added an installable PWA with branding from settings, and a mobile layout with a hamburger menu
- Added audit logging for logins, logouts, search queries and project renames
- Added admin-only project key renames that re-key all issues and keep old keys resolving
- Added a debug-mode SQL profiler in the footer, and persistent file logging with sensitive data masking
- Added `scripts/update.sh` for updating instances

### Changed
- Changed PostgreSQL and Redis containers to start by default without profiles
- Changed the dev overlay port to be set by `SPECIVO_DEV_PORT` (default 8000)
- Changed all route paths to end with a trailing slash
- Changed the activity feed to show 25 entries per page by default, with a configurable page size

### Fixed
- Fixed quick start by adding compose defaults for `SECRET_KEY`, `DATABASE_URL` and `REDIS_URL`
- Fixed the `CORS_ORIGINS` format to a JSON array
- Fixed CSP violations by moving inline scripts into specivo.js and Alpine directives
- Fixed missing CSRF protection on wiki restore, HTML sanitization and wiki link escaping
- Fixed concurrent insert races across services
- Fixed private issues showing in autocomplete and search
- Fixed hybrid search type counts and the comment search source type
- Fixed nginx losing upstreams after container restarts

### Security
- Fixed OpenAPI docs and ReDoc being public in production; they are now admin-only
- Fixed missing rate limits on auth endpoints and emoji reactions
- Fixed missing permission checks on relation delete, resolve/unresolve and description restore
- Fixed non-admins being able to reply to private notes

## [0.1.5] - 2026-03-29

### Fixed
- Fixed zlib CVEs by upgrading the Alpine base image, and CVE-2025-8869 and CVE-2026-1703 by removing pip from it
- Fixed CVE-2026-34073 by upgrading cryptography to 46.0.6
- Fixed static assets using absolute `http://` URLs behind reverse proxies, causing mixed-content blocking on HTTPS

### Changed
- Changed the container to an Alpine base image for a smaller size
- Changed CI to accept a `workflow_call` trigger for reuse

## [0.1.0] - 2026-03-29

### Added
- Added Specivo Community Edition, the first public release
- Added project tracking with issues, nested hierarchy, a workflow engine and time tracking
- Added a wiki with versioning, page hierarchy and a link graph
- Added hybrid search combining full-text and pgvector semantic search with RRF fusion, including searchable attachments
- Added an MCP server with 11 tools for AI agents
- Added the bundled multilingual-e5-small embedding model (MIT, 100 languages), with automatic prefixes for e5, OpenAI and Cohere models
- Added internationalization with Babel and gettext
- Added a frontend plugin architecture for feature-gated pro and enterprise UI
- Added the Navy and Gold theme with self-hosted fonts and vendored Bootstrap, Alpine.js and htmx
- Added versioned static filenames for cache busting
- Added Docker deployment with configurable instance names and an offline bundle

### Security
- Fixed 12 security audit findings covering SQL injection, SSRF, XSS and access control
