"""The knowledge health rules about the link graph itself: ``orphan_page`` and ``broken_link``.

``orphan_page``
    A page of the project's wiki, not in the trash, with no parent page, that
    is not the home page (slug ``home``), and that nothing links to: no link
    of any kind from an issue, a comment or another page (one in the trash
    does not count, nor the page's link to itself) and no decision
    ``documented_in`` it.
``broken_link``
    An issue or a page of the project whose text (description, page, or a
    comment on it) holds a link whose target the reader cannot open: it does
    not exist (``entity_links`` with no target) or the reader may not see it.
    One finding per issue or page, listing the targets as written. A missing
    target and a hidden one look the same, so the report never tells whether
    a hidden item exists:

    - a link into a project the reader may not read (``view_issues`` for an
      issue, ``view_wiki`` for a page) does not count at all;
    - a link to an issue the reader may not see (private, or someone else's)
      counts as broken, as does a file link that resolved to a file of such
      an issue;
    - ``attachment:<id>`` mentions do not count: they resolve against every
      file of the instance.

    A private comment counts only for a reader who may read it. The finding
    depends on the reader, so a dismissal holds until a newer broken link
    turns up (``Finding.evidence_at``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, exists, func, literal, or_, select, union_all

from specivo.core.i18n import gettext as _
from specivo.core.i18n import ngettext
from specivo.core.sql_ids import id_in
from specivo.models.attachment import Attachment
from specivo.models.decision import DecisionLink
from specivo.models.entity_link import (
    KIND_ATTACHMENT_LINK,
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
    comment_page = WikiPage.__table__.alias("comment_page")
    linked = exists(
        select(literal(1))
        .select_from(EntityLink)
        .outerjoin(source, source.c.id == EntityLink.source_wiki_page_id)
        .outerjoin(Journal, Journal.id == EntityLink.source_journal_id)
        .outerjoin(comment_page, comment_page.c.id == Journal.wiki_page_id)
        .where(
            EntityLink.target_wiki_page_id == WikiPage.id,
            # From a page (or a comment on one): not the page itself, nor one in the trash.
            or_(source.c.id.is_(None), and_(source.c.id != WikiPage.id, source.c.deleted_at.is_(None))),
            or_(
                comment_page.c.id.is_(None),
                and_(comment_page.c.id != WikiPage.id, comment_page.c.deleted_at.is_(None)),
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


def _visible_issue_exists(ctx: RuleContext, issue_id: Any) -> ColumnElement[bool]:
    """Issue *issue_id* exists and the reader may see it (a subquery of its own, whatever the outer query joins)."""
    return exists(
        select(literal(1))
        .select_from(Issue)
        .where(Issue.id == issue_id, ctx.access.visible_issue())
        .correlate_except(Issue)
    )


def _hidden_file(ctx: RuleContext) -> ColumnElement[bool]:
    """The link resolved to a file of an issue the reader may not see."""
    return exists(
        select(literal(1))
        .select_from(Attachment)
        .where(
            Attachment.id == EntityLink.target_attachment_id,
            Attachment.container_type == "Issue",
            ~_visible_issue_exists(ctx, Attachment.container_id),
        )
        .correlate_except(Attachment)
    )


def _broken(ctx: RuleContext) -> ColumnElement[bool]:
    """Text links of the project's sources whose target the reader cannot open (see the module docstring)."""
    access = ctx.access
    return and_(
        EntityLink.source_project_id == ctx.project.id,
        EntityLink.kind.in_(TEXT_KINDS),
        or_(
            and_(
                EntityLink.target_type == TARGET_ISSUE,
                id_in(EntityLink.target_project_id, sorted(access.issue_projects)),
                or_(
                    EntityLink.target_issue_id.is_(None),
                    ~_visible_issue_exists(ctx, EntityLink.target_issue_id),
                ),
            ),
            and_(
                EntityLink.target_type == TARGET_WIKI_PAGE,
                id_in(EntityLink.target_project_id, sorted(access.wiki_projects)),
                EntityLink.target_wiki_page_id.is_(None),
            ),
            and_(
                EntityLink.target_type == TARGET_ATTACHMENT,
                EntityLink.kind == KIND_ATTACHMENT_LINK,
                or_(EntityLink.target_attachment_id.is_(None), _hidden_file(ctx)),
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
            func.max(links.c.created_at).label("last_seen"),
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
            "%(count)d link points at an item that does not exist or that you may not see",
            "%(count)d links point at items that do not exist or that you may not see",
            len(targets),
        )
        % {"count": len(targets)},
        facts={"targets": targets[:MAX_LISTED_LINKS], "count": len(targets)},
        detected_at=row.first_seen,
        # The links are the ones the reader may see: a dismissal holds until a newer broken link.
        basis={},
        evidence_at=row.last_seen,
    )
