"""Explicit MCP tool allowlist and read/write permission enforcement."""

from collections.abc import Iterable

from app.mcp.exceptions import MCPToolNotAllowedError
from app.mcp.schemas import MCPToolPolicyEntry
from app.skills.schemas import ExecutionContext


class MCPToolAllowlist:
    """Explicit allowlist gating every MCP tool invocation by server, mode, and permission."""

    def __init__(self, entries: Iterable[MCPToolPolicyEntry] = ()) -> None:
        self._entries: dict[tuple[str, str], MCPToolPolicyEntry] = {}
        for entry in entries:
            self.register(entry)

    def register(self, entry: MCPToolPolicyEntry) -> None:
        """Add an approved tool policy entry, rejecting duplicates."""
        key = (entry.server_name, entry.tool_name)
        if key in self._entries:
            raise ValueError(
                f"Duplicate MCP tool policy for '{entry.server_name}:{entry.tool_name}'."
            )
        self._entries[key] = entry

    def is_allowed(self, server_name: str, tool_name: str) -> bool:
        """Return True if (server_name, tool_name) is explicitly allowlisted."""
        return (server_name.strip().lower(), tool_name.strip()) in self._entries

    def list_entries(self) -> list[MCPToolPolicyEntry]:
        """Return all registered allowlist entries in deterministic order."""
        return [self._entries[key] for key in sorted(self._entries.keys())]

    def authorize(
        self,
        server_name: str,
        tool_name: str,
        context: ExecutionContext,
        *,
        allow_writes: bool = False,
    ) -> MCPToolPolicyEntry:
        """Verify allowlist membership, read/write policy, and deny-by-default permissions."""
        normalized_server = server_name.strip().lower()
        normalized_tool = tool_name.strip()
        entry = self._entries.get((normalized_server, normalized_tool))
        if entry is None:
            raise MCPToolNotAllowedError(
                f"MCP tool '{normalized_tool}' on server '{normalized_server}' is not allowlisted.",
                server_name=normalized_server,
                tool_name=normalized_tool,
            )

        if entry.access_mode == "write" and not allow_writes:
            raise MCPToolNotAllowedError(
                f"Write MCP tool '{normalized_tool}' on server '{normalized_server}' "
                "is blocked by read-only Phase 5 execution policy.",
                server_name=normalized_server,
                tool_name=normalized_tool,
            )

        if entry.required_permission not in context.granted_permissions:
            raise MCPToolNotAllowedError(
                f"Access denied for MCP tool '{normalized_tool}': missing permission "
                f"'{entry.required_permission}'.",
                server_name=normalized_server,
                tool_name=normalized_tool,
            )

        return entry


def build_default_mcp_allowlist() -> MCPToolAllowlist:
    """Build the default read-only Phase 5 MCP tool allowlist."""
    return MCPToolAllowlist(
        [
            MCPToolPolicyEntry(
                server_name="database_server",
                tool_name="db_get_employee_details",
                access_mode="read",
                required_permission="db:read",
            ),
            MCPToolPolicyEntry(
                server_name="database_server",
                tool_name="db_get_projects",
                access_mode="read",
                required_permission="db:read",
            ),
            MCPToolPolicyEntry(
                server_name="database_server",
                tool_name="db_get_tasks",
                access_mode="read",
                required_permission="db:read",
            ),
            MCPToolPolicyEntry(
                server_name="database_server",
                tool_name="db_get_department_info",
                access_mode="read",
                required_permission="db:read",
            ),
            MCPToolPolicyEntry(
                server_name="api_server",
                tool_name="api_get_customer_activity",
                access_mode="read",
                required_permission="api:read",
            ),
            MCPToolPolicyEntry(
                server_name="document_server",
                tool_name="doc_search_documents",
                access_mode="read",
                required_permission="documents:read",
            ),
            MCPToolPolicyEntry(
                server_name="document_server",
                tool_name="doc_list_documents",
                access_mode="read",
                required_permission="documents:read",
            ),
        ]
    )
