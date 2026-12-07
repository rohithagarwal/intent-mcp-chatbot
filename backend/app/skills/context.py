"""Task-local request ExecutionContext propagation for stateless skills and providers."""

from __future__ import annotations

import contextvars

from app.skills.schemas import ExecutionContext

_EXECUTION_CONTEXT_VAR: contextvars.ContextVar[ExecutionContext | None] = contextvars.ContextVar(
    "skill_execution_context",
    default=None,
)


def set_execution_context(context: ExecutionContext | None) -> contextvars.Token[ExecutionContext | None]:
    """Bind the active request ExecutionContext for the current asyncio task."""
    return _EXECUTION_CONTEXT_VAR.set(context)


def reset_execution_context(token: contextvars.Token[ExecutionContext | None]) -> None:
    """Restore the prior ExecutionContext bound in the current asyncio task."""
    _EXECUTION_CONTEXT_VAR.reset(token)


def get_execution_context() -> ExecutionContext | None:
    """Return the active request ExecutionContext, or None if unbound."""
    return _EXECUTION_CONTEXT_VAR.get()
