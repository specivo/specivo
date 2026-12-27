"""The comments ``$git`` writes on a mirrored issue when something happens to the forge issue.

Built from the link's own address and a fixed list of reasons, never from
text in a payload.
"""

from __future__ import annotations

from specivo.core.i18n import gettext as _
from specivo.hooks.providers import provider_label
from specivo.models.issue_mirror import MirroredIssue
from specivo.services.issue_mirror.text import issue_url

STATE_OPEN = "open"
STATE_CLOSED = "closed"


def link_ref(link: MirroredIssue) -> str:
    """``owner/repo#8`` of the link as it is now."""
    return f"{link.repo_full_name}#{link.external_number}"


def link_markdown(link: MirroredIssue) -> str:
    """``[owner/repo#8](https://...)`` of the link as it is now."""
    url = issue_url(link.host, link.repo_full_name, link.external_number)
    return f"[{link_ref(link)}]({url})"


def state_note(link: MirroredIssue, state: str, reason: str | None) -> str:
    """The forge issue was closed (with GitHub's *reason* when it is a known one) or reopened."""
    names = {"ref": link_markdown(link), "forge": provider_label(link.provider)}
    if state != STATE_CLOSED:
        return _("{ref} was reopened on {forge}.").format(**names)
    messages = {
        "completed": _("{ref} was closed as completed on {forge}."),
        "not_planned": _("{ref} was closed as not planned on {forge}."),
        "duplicate": _("{ref} was closed as a duplicate on {forge}."),
    }
    return messages.get(reason or "", _("{ref} was closed on {forge}.")).format(**names)


def deleted_note(link: MirroredIssue) -> str:
    ref = link_ref(link)
    return _("{ref} was deleted on {forge}. This issue stays.").format(ref=ref, forge=provider_label(link.provider))


def comment_deleted_note(provider: str) -> str:
    """What stays of a copied comment that was deleted on the forge; it names nobody."""
    return _("*This comment was deleted on {forge}.*").format(forge=provider_label(provider))


def moved_note(link: MirroredIssue, old_ref: str) -> str:
    """The forge issue *old_ref* was transferred and is now *link*."""
    return _("{old} was transferred on {forge} and is now {new}.").format(
        old=old_ref, forge=provider_label(link.provider), new=link_markdown(link)
    )


def gone_note(link: MirroredIssue) -> str:
    """The forge issue was transferred to a repository that is not named here."""
    ref = link_ref(link)
    return _("{ref} was transferred to another repository on {forge}. Later changes there are not followed.").format(
        ref=ref, forge=provider_label(link.provider)
    )
