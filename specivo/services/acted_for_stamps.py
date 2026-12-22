"""Every row an agent writes for a person records that person: journals, files and time entries.

The value comes from the acting principal (:mod:`specivo.services.acting_principal`)
when the row is inserted, however it is written, so no write path can forget
it. A value the writer set itself is kept. Registered by ``acting_principal``,
which every path that sets a principal imports.

- A history entry (``journals``) records the API key and the person acted for:
  "by build-bot on behalf of Alex".
- A file (``attachments``) records the person: an agent's file counts as that
  person's own only, never as the own file of whoever the agent works for
  after an administrator moves it (``agent_write_guard``).
- A time entry (``time_entries``) records the person the agent logged it for.
- A wiki version (``wiki_contents``) records the person the agent wrote it for.
- A history entry, a wiki version (``wiki_contents``) and an issue record the
  agent session (connection window) they were written in, the start of their
  evidence trail (``evidence_trail``). Any API key call records it, a person's
  own key included; a signed-in session has none. It is a value copied from the
  context, so the write runs no extra statement.

The person acted for (on history entries, files, time entries and wiki versions) is recorded
only for a service account working for a person; a person's own key, an
autonomous agent and a signed-in session record none.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import event

from specivo.models.attachment import Attachment
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.time_entry import TimeEntry
from specivo.models.wiki import WikiContent
from specivo.services import acting_principal


@event.listens_for(Journal, "before_insert")
def _attribute_journal(_mapper: Any, _connection: Any, journal: Journal) -> None:
    """Record the API key and the person acted for on every history entry the principal's actor writes."""
    principal = acting_principal.principal_for(journal.user_id)
    if principal is None:
        return
    if journal.api_key_id is None:
        journal.api_key_id = principal.api_key_id
    if journal.on_behalf_of_id is None:
        journal.on_behalf_of_id = principal.on_behalf_of_id
    if journal.agent_session_id is None:
        journal.agent_session_id = principal.agent_session_id


def _session_of(author_id: int | None) -> int | None:
    """The agent session of the current principal when *author_id* is its actor, else None."""
    principal = acting_principal.principal_for(author_id) if author_id is not None else None
    return principal.agent_session_id if principal is not None else None


@event.listens_for(WikiContent, "before_insert")
def _attribute_wiki_version(_mapper: Any, _connection: Any, content: WikiContent) -> None:
    """Record the agent session a wiki version was written in, and the person an agent wrote it for."""
    if content.agent_session_id is None:
        content.agent_session_id = _session_of(content.author_id)
    if content.on_behalf_of_id is None:
        content.on_behalf_of_id = acting_principal.person_acted_for(content.author_id)


@event.listens_for(Issue, "before_insert")
def _attribute_issue(_mapper: Any, _connection: Any, issue: Issue) -> None:
    """Record the agent session an issue was created in."""
    if issue.agent_session_id is None:
        issue.agent_session_id = _session_of(issue.author_id)


@event.listens_for(Attachment, "before_insert")
def _attribute_attachment(_mapper: Any, _connection: Any, attachment: Attachment) -> None:
    """Record the person an agent uploads a file for."""
    if attachment.on_behalf_of_id is None:
        attachment.on_behalf_of_id = acting_principal.person_acted_for(attachment.author_id)


@event.listens_for(TimeEntry, "before_insert")
def _attribute_time_entry(_mapper: Any, _connection: Any, entry: TimeEntry) -> None:
    """Record the person an agent logs time for."""
    if entry.on_behalf_of_id is None:
        entry.on_behalf_of_id = acting_principal.person_acted_for(entry.user_id)
