"""MCP-backed implementations of Phase 4 data provider protocols."""

from __future__ import annotations

from typing import Any

from app.mcp.client import MCPClientManager
from app.mcp.exceptions import MCPBackpressureError, MCPError
from app.skills.base import SkillExecutionError
from app.skills.context import get_execution_context


class _BaseMCPDataProvider:
    """Shared fail-closed MCP invocation helper bound to request ExecutionContext."""

    def __init__(self, mcp_client: MCPClientManager) -> None:
        self._mcp_client = mcp_client

    async def _invoke_tool(
        self,
        *,
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        context = get_execution_context()
        if context is None:
            raise SkillExecutionError(
                f"Denied MCP call '{server_name}.{tool_name}': missing active request ExecutionContext."
            )

        clean_args = {key: value for key, value in arguments.items() if value is not None}
        try:
            result = await self._mcp_client.call_tool(
                server_name,
                tool_name,
                clean_args,
                context,
            )
        except MCPBackpressureError:
            raise
        except MCPError as exc:
            raise SkillExecutionError(exc.message) from exc
        return result.data


class MCPDatabaseDataProvider(_BaseMCPDataProvider):
    """MCP-backed implementation of DatabaseDataProvider via `database_server`."""

    async def get_employee_details(
        self,
        *,
        employee_name: str | None = None,
        employee_id: str | None = None,
    ) -> list[dict[str, Any]]:
        data = await self._invoke_tool(
            server_name="database_server",
            tool_name="db_get_employee_details",
            arguments={
                "employee_name": employee_name,
                "employee_id": employee_id,
            },
        )
        rows = data.get("employees")
        if not isinstance(rows, list):
            raise SkillExecutionError("MCP database_server returned invalid 'employees' payload.")
        return list(rows)

    async def get_projects(
        self,
        *,
        employee_name: str | None = None,
        employee_id: str | None = None,
        project_name: str | None = None,
        project_status: str | None = None,
        department_name: str | None = None,
    ) -> list[dict[str, Any]]:
        data = await self._invoke_tool(
            server_name="database_server",
            tool_name="db_get_projects",
            arguments={
                "employee_name": employee_name,
                "employee_id": employee_id,
                "project_name": project_name,
                "project_status": project_status,
                "department_name": department_name,
            },
        )
        rows = data.get("projects")
        if not isinstance(rows, list):
            raise SkillExecutionError("MCP database_server returned invalid 'projects' payload.")
        return list(rows)

    async def get_tasks(
        self,
        *,
        project_name: str | None = None,
        employee_name: str | None = None,
        employee_id: str | None = None,
        task_status: str | None = None,
    ) -> list[dict[str, Any]]:
        data = await self._invoke_tool(
            server_name="database_server",
            tool_name="db_get_tasks",
            arguments={
                "project_name": project_name,
                "employee_name": employee_name,
                "employee_id": employee_id,
                "task_status": task_status,
            },
        )
        rows = data.get("tasks")
        if not isinstance(rows, list):
            raise SkillExecutionError("MCP database_server returned invalid 'tasks' payload.")
        return list(rows)

    async def get_department_info(
        self,
        *,
        department_name: str | None = None,
    ) -> list[dict[str, Any]]:
        data = await self._invoke_tool(
            server_name="database_server",
            tool_name="db_get_department_info",
            arguments={"department_name": department_name},
        )
        rows = data.get("departments")
        if not isinstance(rows, list):
            raise SkillExecutionError("MCP database_server returned invalid 'departments' payload.")
        return list(rows)


class MCPAPIDataProvider(_BaseMCPDataProvider):
    """MCP-backed implementation of APIDataProvider via `api_server`."""

    async def get_customer_activity(
        self,
        *,
        customer_name: str | None = None,
        customer_id: str | None = None,
        time_period: str | None = None,
    ) -> dict[str, Any]:
        data = await self._invoke_tool(
            server_name="api_server",
            tool_name="api_get_customer_activity",
            arguments={
                "customer_name": customer_name,
                "customer_id": customer_id,
                "time_period": time_period,
            },
        )
        activities = data.get("activities", [])
        if not isinstance(activities, list):
            raise SkillExecutionError("MCP api_server returned invalid 'activities' payload.")
        return {
            "customer": data.get("customer"),
            "activities": list(activities),
        }


class MCPDocumentDataProvider(_BaseMCPDataProvider):
    """MCP-backed implementation of DocumentDataProvider via `document_server`."""

    async def search_documents(
        self,
        *,
        policy_topic: str | None = None,
        document_name: str | None = None,
        search_query: str | None = None,
        top_k: int | None = None,
        include_synthetic: bool | None = None,
    ) -> list[dict[str, Any]]:
        data = await self._invoke_tool(
            server_name="document_server",
            tool_name="doc_search_documents",
            arguments={
                "policy_topic": policy_topic,
                "document_name": document_name,
                "search_query": search_query,
                "top_k": top_k,
                "include_synthetic": include_synthetic,
            },
        )
        excerpts = data.get("excerpts")
        if not isinstance(excerpts, list):
            raise SkillExecutionError("MCP document_server returned invalid 'excerpts' payload.")
        return list(excerpts)

    async def list_documents(
        self,
        *,
        include_synthetic: bool | None = None,
    ) -> list[dict[str, Any]]:
        """List approved repository documents through `document_server.doc_list_documents`."""
        data = await self._invoke_tool(
            server_name="document_server",
            tool_name="doc_list_documents",
            arguments={"include_synthetic": include_synthetic},
        )
        documents = data.get("documents")
        if not isinstance(documents, list):
            raise SkillExecutionError("MCP document_server returned invalid 'documents' payload.")
        return list(documents)
