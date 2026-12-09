"""The knowledge health rules about the link graph itself: ``orphan_page`` and ``broken_link``.

``orphan_page``
    A page of the project's wiki, not in the trash, with no parent page, that
    is not the home page (slug ``home``), and that nothing links to: no link
    of any kind from an issue, a comment or another page (one in the trash
    does not count, nor the page's link to itself) and no decision
    ``documented_in`` it.
``broken_link``
    An issue or a page of the project whose text (description, page, or a
    comment on it) holds a link whose target does not exist
    (``entity_links`` with no target, the rows ``ix_entity_links_unresolved``
    holds). One finding per issue or page, listing the targets as written. A
    link only counts when the reader may read the project it points into
    (``view_issues`` for an issue, ``view_wiki`` for a page): otherwise the
    report would tell an existing hidden item (a resolved link, no finding)
    from a missing one. A private comment counts only for a reader who may
    read it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, exists, func, literal, or_, select, union_all

from specivo.core.i18n import gettext as _
from specivo.core.i18n import ngettext
from specivo.models.decision import DecisionLink
from specivo.models.entity_link import (
    TARGET_ATTACHMENT,
    TARGET_ISSUE,
    TARGET_WIKI_PAGE,
    TEXT_KINDS,
    EntityLink,
)
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.wiki import WikiPage
from specivo.services import knowledge_health_subjects as subjects
from specivo.services.entity_link_types import ISSUE, WIKI_PAGE, wiki_ref
from specivo.services.knowledge_health import Finding, RuleContext

if TYPE_CHECKING:
    from sqlalchemy import ColumnElement, Select

ORPHAN_PAGE = "orphan_page"
BROKEN_LINK = "broken_link"
HOME_SLUG = "home"
#: The most broken targets one finding lists in its facts (``count`` has them all).
MAX_LISTED_LINKS = 50


# -- orphan_page ------------------------------------------------------------------------------


async def orphan_page(ctx: RuleContext) -> list[Finding]:
    """See the module docstring."""
    source = WikiPage.__table__.alias("source_page")
    linked = exists(
        select(literal(1))
        .select_from(EntityLink)
        .outerjoin(source, source.c.id == EntityLink.source_wiki_page_id)
        .where(
            EntityLink.target_wiki_page_id == WikiPage.id,
            or_(
                EntityLink.source_wiki_page_id.is_(None),
                and_(source.c.id != WikiPage.id, source.c.deleted_at.is_(None)),
            ),
        )
    )
    documented = exists(
        select(literal(1)).select_from(DecisionLink).where(DecisionLink.target_wiki_page_id == WikiPage.id)
    )
    stmt = (
        select(WikiPage.id, WikiPage.slug, WikiPage.title, WikiPage.created_at)
        .where(
            subjects.page_in(ctx.project.id),
            WikiPage.parent_id.is_(None),
            WikiPage.slug != HOME_SLUG,
            ~linked,
            ~documented,
        )
        .order_by(WikiPage.created_at.desc(), WikiPage.id)
        .limit(ctx.cap)
    )
    only = ctx.only(WIKI_PAGE)
    if only is not None:
        stmt = stmt.where(WikiPage.id == only)
    return [
        Finding(
            rule=ORPHAN_PAGE,
            subject_type=WIKI_PAGE,
            subject_id=row.id,
            subject_ref=wiki_ref(ctx.project.key, row.slug),
            title=row.title,
            reason=_("No issue, page or decision links to this page and it has no parent page"),
            facts={},
            detected_at=row.created_at,
        )
        for row in await ctx.fetch(stmt)
    ]


# -- broken_link ------------------------------------------------------------------------------


def _broken(ctx: RuleContext) -> ColumnElement[bool]:
    """Text links of the project's sources with no target, into projects the reader may read."""
    access = ctx.access
    return and_(
        EntityLink.source_project_id == ctx.project.id,
        EntityLink.kind.in_(TEXT_KINDS),
        EntityLink.target_issue_id.is_(None),
        EntityLink.target_wiki_page_id.is_(None),
        EntityLink.target_attachment_id.is_(None),
        or_(
            and_(
                EntityLink.target_type == TARGET_ISSUE,
                EntityLink.target_project_id.in_(sorted(access.issue_projects)),
            ),
            and_(
                EntityLink.target_type == TARGET_WIKI_PAGE,
                EntityLink.target_project_id.in_(sorted(access.wiki_projects)),
            ),
            and_(
                EntityLink.target_type == TARGET_ATTACHMENT,
                or_(EntityLink.target_project_id.is_(None), EntityLink.target_project_id == ctx.project.id),
            ),
        ),
    )


def _columns(subject_type: str, subject_id: Any, key: Any, title: Any) -> list[Any]:
    return [
        literal(subject_type).label("subject_type"),
        subject_id.label("subject_id"),
        key.label("subject_key"),
        title.label("title"),
        EntityLink.target_ref,
        EntityLink.created_at,
    ]


def _issue_branches(ctx: RuleContext) -> list[Select[Any]]:
    """Broken links in the descriptions of the reader's visible issues, and in the comments they may read."""
    if not ctx.access.issues or ctx.skips(ISSUE):
        return []
    columns = _columns(ISSUE, Issue.id, func.concat(Issue.project_key, "-", Issue.sequence_number), Issue.subject)
    where = [_broken(ctx), ctx.access.visible_issue()]
    only = ctx.only(ISSUE)
    if only is not None:
        where.append(Issue.id == only)
    in_text = select(*columns).select_from(EntityLink).join(Issue, Issue.id == EntityLink.source_issue_id)
    in_comment = (
        select(*columns)
        .select_from(EntityLink)
        .join(Journal, Journal.id == EntityLink.source_journal_id)
        .join(Issue, Issue.id == Journal.issue_id)
        .where(ctx.access.readable_note())
    )
    return [in_text.where(*where), in_comment.where(*where)]


def _page_branches(ctx: RuleContext) -> list[Select[Any]]:
    """Broken links in the project's pages and in their comments, for a reader of its wiki."""
    if not ctx.access.wiki or ctx.skips(WIKI_PAGE):
        return []
    columns = _columns(WIKI_PAGE, WikiPage.id, WikiPage.slug, WikiPage.title)
    where = [_broken(ctx), subjects.page_in(ctx.project.id)]
    only = ctx.only(WIKI_PAGE)
    if only is not None:
        where.append(WikiPage.id == only)
    in_text = select(*columns).select_from(EntityLink).join(WikiPage, WikiPage.id == EntityLink.source_wiki_page_id)
    in_comment = (
        select(*columns)
        .select_from(EntityLink)
        .join(Journal, Journal.id == EntityLink.source_journal_id)
        .join(WikiPage, WikiPage.id == Journal.wiki_page_id)
        .where(ctx.access.readable_note())
    )
    return [in_text.where(*where), in_comment.where(*where)]


async def broken_link(ctx: RuleContext) -> list[Finding]:
    """See the module docstring."""
    branches = _issue_branches(ctx) + _page_branches(ctx)
    if not branches:
        return []
    links = union_all(*branches).subquery("links")
    first_seen = func.min(links.c.created_at)
    stmt = (
        select(
            links.c.subject_type,
            links.c.subject_id,
            links.c.subject_key,
            links.c.title,
            func.array_agg(func.distinct(links.c.target_ref)).label("targets"),
            first_seen.label("first_seen"),
        )
        .group_by(links.c.subject_type, links.c.subject_id, links.c.subject_key, links.c.title)
        .order_by(first_seen.desc(), links.c.subject_type, links.c.subject_id)
        .limit(ctx.cap)
    )
    return [_broken_finding(ctx, row) for row in await ctx.fetch(stmt)]


def _broken_finding(ctx: RuleContext, row: Any) -> Finding:
    targets = sorted(row.targets)
    subject_ref = row.subject_key if row.subject_type == ISSUE else wiki_ref(ctx.project.key, row.subject_key)
    return Finding(
        rule=BROKEN_LINK,
        subject_type=row.subject_type,
        subject_id=row.subject_id,
        subject_ref=subject_ref,
        title=row.title,
        reason=ngettext(
            "%(count)d link points at an item that does not exist",
            "%(count)d links point at items that do not exist",
            len(targets),
        )
        % {"count": len(targets)},
        facts={"targets": targets[:MAX_LISTED_LINKS], "count": len(targets)},
        detected_at=row.first_seen,
    )
