"""Synthetic in-memory demonstration providers for Phase 4 testing.

All records emitted here are strictly synthetic demonstration data and are
marked with `is_synthetic=True`. In Phase 5, MCP-backed providers implementing
the same protocols will replace these in-memory implementations.
"""

from typing import Any

from app.skills.providers.workplace_store import load_workplace_dataset

_SYNTHETIC_EMPLOYEES: list[dict[str, Any]] = [
    {
        "employee_id": "EMP-101",
        "name": "Rohit Sharma",
        "role": "Senior AI Engineer",
        "department": "AI Engineering",
        "email": "rohit.sharma@synthetic-demo.local",
        "is_synthetic": True,
    },
    {
        "employee_id": "EMP-102",
        "name": "John Carter",
        "role": "Backend Lead",
        "department": "Platform Engineering",
        "email": "john.carter@synthetic-demo.local",
        "is_synthetic": True,
    },
    {
        "employee_id": "EMP-103",
        "name": "Ananya Rao",
        "role": "Product Analyst",
        "department": "Enterprise Operations",
        "email": "ananya.rao@synthetic-demo.local",
        "is_synthetic": True,
    },
]

_SYNTHETIC_PROJECTS: list[dict[str, Any]] = [
    {
        "project_id": "PRJ-201",
        "project_name": "MCP Gateway Rollout",
        "owner_employee": "Rohit Sharma",
        "owner_employee_id": "EMP-101",
        "status": "pending",
        "department": "AI Engineering",
        "deadline": "2027-01-15",
        "is_synthetic": True,
    },
    {
        "project_id": "PRJ-202",
        "project_name": "Guardrails Audit Pipeline",
        "owner_employee": "Rohit Sharma",
        "owner_employee_id": "EMP-101",
        "status": "active",
        "department": "AI Engineering",
        "deadline": "2026-12-28",
        "is_synthetic": True,
    },
    {
        "project_id": "PRJ-203",
        "project_name": "Neon Schema Migration",
        "owner_employee": "John Carter",
        "owner_employee_id": "EMP-102",
        "status": "pending",
        "department": "Platform Engineering",
        "deadline": "2027-01-30",
        "is_synthetic": True,
    },
    {
        "project_id": "PRJ-204",
        "project_name": "CRM Sync Connector",
        "owner_employee": "Ananya Rao",
        "owner_employee_id": "EMP-103",
        "status": "completed",
        "department": "Enterprise Operations",
        "deadline": "2026-11-20",
        "is_synthetic": True,
    },
]

_SYNTHETIC_TASKS: list[dict[str, Any]] = [
    {
        "task_id": "TSK-301",
        "title": "Define MCP tool allowlist schema",
        "project_name": "MCP Gateway Rollout",
        "assignee": "Rohit Sharma",
        "status": "pending",
        "is_synthetic": True,
    },
    {
        "task_id": "TSK-302",
        "title": "Implement prompt injection filter tests",
        "project_name": "Guardrails Audit Pipeline",
        "assignee": "Rohit Sharma",
        "status": "in_progress",
        "is_synthetic": True,
    },
    {
        "task_id": "TSK-303",
        "title": "Provision Neon staging branch",
        "project_name": "Neon Schema Migration",
        "assignee": "John Carter",
        "status": "pending",
        "is_synthetic": True,
    },
]

_SYNTHETIC_DEPARTMENTS: list[dict[str, Any]] = [
    {
        "department_name": "AI Engineering",
        "head": "Rohit Sharma",
        "employee_count": 12,
        "active_projects_count": 2,
        "is_synthetic": True,
    },
    {
        "department_name": "Platform Engineering",
        "head": "John Carter",
        "employee_count": 15,
        "active_projects_count": 1,
        "is_synthetic": True,
    },
    {
        "department_name": "Enterprise Operations",
        "head": "Ananya Rao",
        "employee_count": 9,
        "active_projects_count": 1,
        "is_synthetic": True,
    },
]

_SYNTHETIC_CRM: dict[str, dict[str, Any]] = {
    "acme corp": {
        "customer": {
            "customer_id": "CUST-501",
            "customer_name": "Acme Corp",
            "tier": "Enterprise",
            "account_manager": "Ananya Rao",
            "status": "Active",
            "is_synthetic": True,
        },
        "activities": [
            {
                "activity_id": "ACT-901",
                "date": "2026-12-01",
                "activity_type": "Executive Review",
                "summary": "Reviewed Q1 onboarding milestones and SLA targets.",
                "is_synthetic": True,
            },
            {
                "activity_id": "ACT-902",
                "date": "2026-11-24",
                "activity_type": "Support Ticket",
                "summary": "Resolved SSO configuration question within 2 hours.",
                "is_synthetic": True,
            },
        ],
    },
}

_SYNTHETIC_DOCUMENTS: list[dict[str, Any]] = [
    {
        "document_name": "Synthetic_Project_Allocation_Policy.pdf",
        "section": "Section 2.1 - Concurrent Project Limits",
        "policy_topic": "project allocation policy",
        "excerpt": (
            "Engineers may hold at most 2 concurrent active or pending projects, "
            "with no more than 1 pending project awaiting kickoff approval."
        ),
        "relevance_score": 0.96,
        "is_synthetic": True,
    },
    {
        "document_name": "Synthetic_Company_Leave_Policy.docx",
        "section": "Section 4.2 - Annual & Earned Leave Eligibility",
        "policy_topic": "leave policy",
        "excerpt": (
            "Full-time employees accrue 18 days of annual leave per calendar year "
            "after completing their 90-day probation period, subject to manager approval "
            "and project handover coverage."
        ),
        "relevance_score": 0.95,
        "is_synthetic": True,
    },
]


class SyntheticDatabaseDataProvider:
    """In-memory synthetic implementation of DatabaseDataProvider."""

    _MAX_ROWS = 50

    @staticmethod
    def _employees() -> list[dict[str, Any]]:
        ds = load_workplace_dataset()
        return list(ds.employees) if ds is not None else _SYNTHETIC_EMPLOYEES

    @staticmethod
    def _projects() -> list[dict[str, Any]]:
        ds = load_workplace_dataset()
        return list(ds.projects) if ds is not None else _SYNTHETIC_PROJECTS

    @staticmethod
    def _tasks() -> list[dict[str, Any]]:
        ds = load_workplace_dataset()
        return list(ds.tasks) if ds is not None else _SYNTHETIC_TASKS

    @staticmethod
    def _departments() -> list[dict[str, Any]]:
        ds = load_workplace_dataset()
        return list(ds.departments) if ds is not None else _SYNTHETIC_DEPARTMENTS

    async def get_employee_details(
        self,
        *,
        employee_name: str | None = None,
        employee_id: str | None = None,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        name_q = employee_name.strip().lower() if employee_name else None
        id_q = employee_id.strip().lower() if employee_id else None

        for emp in self._employees():
            if id_q and emp["employee_id"].lower() != id_q:
                continue
            if name_q and name_q not in emp["name"].lower():
                continue
            results.append(
                {
                    "employee_id": emp["employee_id"],
                    "name": emp["name"],
                    "role": emp["role"],
                    "department": emp["department"],
                    "email": emp["email"],
                    "is_synthetic": True,
                }
            )
            if len(results) >= self._MAX_ROWS:
                break
        return results

    async def get_projects(
        self,
        *,
        employee_name: str | None = None,
        employee_id: str | None = None,
        project_name: str | None = None,
        project_status: str | None = None,
        department_name: str | None = None,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        emp_name_q = employee_name.strip().lower() if employee_name else None
        emp_id_q = employee_id.strip().lower() if employee_id else None
        proj_q = project_name.strip().lower() if project_name else None
        dept_q = department_name.strip().lower() if department_name else None
        status_q = project_status.strip().lower() if project_status else None

        for prj in self._projects():
            if emp_id_q and prj["owner_employee_id"].lower() != emp_id_q:
                continue
            if emp_name_q and emp_name_q not in prj["owner_employee"].lower():
                continue
            if proj_q and proj_q not in prj["project_name"].lower():
                continue
            if dept_q and dept_q not in prj["department"].lower():
                continue
            if status_q and status_q != "all" and prj["status"].lower() != status_q:
                continue
            results.append(
                {
                    "project_id": prj["project_id"],
                    "project_name": prj["project_name"],
                    "owner_employee": prj["owner_employee"],
                    "owner_employee_id": prj["owner_employee_id"],
                    "status": prj["status"],
                    "department": prj["department"],
                    "deadline": prj["deadline"],
                    "is_synthetic": True,
                }
            )
            if len(results) >= self._MAX_ROWS:
                break
        return results

    async def get_tasks(
        self,
        *,
        project_name: str | None = None,
        employee_name: str | None = None,
        employee_id: str | None = None,
        task_status: str | None = None,
    ) -> list[dict[str, Any]]:
        emp_name_q = employee_name.strip().lower() if employee_name else None
        if employee_id and not emp_name_q:
            for emp in self._employees():
                if emp["employee_id"].lower() == employee_id.strip().lower():
                    emp_name_q = emp["name"].lower()
                    break

        proj_q = project_name.strip().lower() if project_name else None
        status_q = task_status.strip().lower() if task_status else None

        results: list[dict[str, Any]] = []
        for task in self._tasks():
            if proj_q and proj_q not in task["project_name"].lower():
                continue
            if emp_name_q and emp_name_q not in task["assignee"].lower():
                continue
            if status_q and status_q != "all" and task["status"].lower() != status_q:
                continue
            results.append(
                {
                    "task_id": task["task_id"],
                    "title": task["title"],
                    "project_name": task["project_name"],
                    "assignee": task["assignee"],
                    "status": task["status"],
                    "is_synthetic": True,
                }
            )
            if len(results) >= self._MAX_ROWS:
                break
        return results

    async def get_department_info(
        self,
        *,
        department_name: str | None = None,
    ) -> list[dict[str, Any]]:
        dept_q = department_name.strip().lower() if department_name else None
        results: list[dict[str, Any]] = []
        for dept in self._departments():
            if dept_q and dept_q not in dept["department_name"].lower():
                continue
            results.append(
                {
                    "department_name": dept["department_name"],
                    "head": dept["head"],
                    "employee_count": dept["employee_count"],
                    "active_projects_count": dept["active_projects_count"],
                    "is_synthetic": True,
                }
            )
            if len(results) >= self._MAX_ROWS:
                break
        return results


class SyntheticAPIDataProvider:
    """In-memory synthetic implementation of APIDataProvider."""

    async def get_customer_activity(
        self,
        *,
        customer_name: str | None = None,
        customer_id: str | None = None,
        time_period: str | None = None,
    ) -> dict[str, Any]:
        del time_period  # Reserved for time-window filtering in Phase 5 MCP API server
        name_q = customer_name.strip().lower() if customer_name else None
        id_q = customer_id.strip().lower() if customer_id else None

        for entry in _SYNTHETIC_CRM.values():
            cust = entry["customer"]
            if id_q and cust["customer_id"].lower() == id_q:
                return {"customer": dict(cust), "activities": [dict(a) for a in entry["activities"]]}
            if name_q and name_q in cust["customer_name"].lower():
                return {"customer": dict(cust), "activities": [dict(a) for a in entry["activities"]]}

        return {"customer": None, "activities": []}


class SyntheticDocumentDataProvider:
    """In-memory synthetic implementation of DocumentDataProvider."""

    async def search_documents(
        self,
        *,
        policy_topic: str | None = None,
        document_name: str | None = None,
        search_query: str | None = None,
        top_k: int | None = None,
        include_synthetic: bool | None = None,
    ) -> list[dict[str, Any]]:
        if include_synthetic is False:
            return []

        topic_q = policy_topic.strip().lower() if policy_topic else None
        doc_q = document_name.strip().lower() if document_name else None
        text_q = search_query.strip().lower() if search_query else None

        if not topic_q and not doc_q and not text_q:
            all_docs = [dict(doc) for doc in _SYNTHETIC_DOCUMENTS]
            return all_docs[:top_k] if top_k is not None else all_docs

        matches: list[dict[str, Any]] = []
        for doc in _SYNTHETIC_DOCUMENTS:
            haystack = (
                f"{doc['document_name']} {doc['policy_topic']} "
                f"{doc['section']} {doc['excerpt']}"
            ).lower()
            if doc_q and doc_q in doc["document_name"].lower():
                matches.append(dict(doc))
            elif topic_q and topic_q in haystack:
                matches.append(dict(doc))
            elif text_q and any(word in haystack for word in text_q.split() if len(word) > 2):
                matches.append(dict(doc))
        return matches[:top_k] if top_k is not None else matches

    async def semantic_search_documents(
        self,
        *,
        policy_topic: str | None = None,
        document_name: str | None = None,
        search_query: str | None = None,
        top_k: int | None = None,
        include_synthetic: bool | None = None,
    ) -> list[dict[str, Any]]:
        """Delegate synthetic semantic search requests cleanly through the synthetic corpus."""
        return await self.search_documents(
            policy_topic=policy_topic,
            document_name=document_name,
            search_query=search_query,
            top_k=top_k,
            include_synthetic=include_synthetic,
        )
