"""Drop the per-request state a long-lived task inherited from the request that started it.

An asyncio task copies the context it is created in. A task started while a
request is handled (an MCP session's server loop, opened by its ``initialize``
request; a timer that writes an audit summary later) therefore carries that
request's context variables for its whole life: the SQL debug query list, the
audit event buffer, the markdown render budget, the API key's project scope
and the statement timeout's request class. They keep the request's objects
alive (and the SQL debug list keeps growing when the task runs queries), and
a budget, a scope or a statement timeout meant for one request would apply to
work it never asked for. :func:`forget_request_state` resets them to "no
request" in the calling task only.
"""

from __future__ import annotations


def forget_request_state() -> None:
    """Reset the request-scoped context variables in the current task (its copy of the context)."""
    from specivo.core.middleware import _sql_debug_queries
    from specivo.core.statement_timeout import _request_class
    from specivo.services.api_key_scope import _current_scope
    from specivo.services.markdown_budget import _request_budget
    from specivo.services.security_audit_service import _audit_context

    _sql_debug_queries.set(None)
    _audit_context.set(None)
    _request_budget.set(None)
    _current_scope.set(None)
    _request_class.set(None)
