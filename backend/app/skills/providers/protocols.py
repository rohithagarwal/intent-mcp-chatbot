"""Protocol interfaces decoupling Phase 4 skills from Phase 5 MCP backends."""

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class DatabaseDataProvider(Protocol):
    """Data access protocol for employee, project, task, and department queries."""

    async def get_employee_details(
        self,
        *,
        employee_name: str | None = None,
        employee_id: str | None = None,
    ) -> list[dict[str, Any]]: ...

    async def get_projects(
        self,
        *,
        employee_name: str | None = None,
        employee_id: str | None = None,
        project_name: str | None = None,
        project_status: str | None = None,
        department_name: str | None = None,
    ) -> list[dict[str, Any]]: ...

    async def get_tasks(
        self,
        *,
        project_name: str | None = None,
        employee_name: str | None = None,
        employee_id: str | None = None,
        task_status: str | None = None,
    ) -> list[dict[str, Any]]: ...

    async def get_department_info(
        self,
        *,
        department_name: str | None = None,
    ) -> list[dict[str, Any]]: ...


@runtime_checkable
class APIDataProvider(Protocol):
    """External REST/CRM data access protocol."""

    async def get_customer_activity(
        self,
        *,
        customer_name: str | None = None,
        customer_id: str | None = None,
        time_period: str | None = None,
    ) -> dict[str, Any]: ...


@runtime_checkable
class DocumentDataProvider(Protocol):
    """Policy and document repository retrieval protocol."""

    async def search_documents(
        self,
        *,
        policy_topic: str | None = None,
        document_name: str | None = None,
        search_query: str | None = None,
    ) -> list[dict[str, Any]]: ...

    async def semantic_search_documents(
        self,
        *,
        policy_topic: str | None = None,
        document_name: str | None = None,
        search_query: str | None = None,
        top_k: int | None = None,
        include_synthetic: bool | None = None,
    ) -> list[dict[str, Any]]: ...
