"""Resolve email recipients only from the shared verified synthetic workplace dataset."""
from dataclasses import dataclass
import re
from typing import Literal

from app.skills.providers.workplace_store import WorkplaceDataset, load_workplace_dataset


class RecipientResolutionError(ValueError):
    pass


class UnknownRecipientError(RecipientResolutionError):
    pass


class AmbiguousRecipientError(RecipientResolutionError):
    def __init__(self, candidates: list[str]):
        self.candidates = candidates
        super().__init__("Recipient name matches multiple employees; please specify the employee ID or full name.")


class RecipientEmailMissingError(RecipientResolutionError):
    pass


_EXTERNAL_EMAIL_RE = re.compile(r"^[^@\s<>\"'\\;]+@[^@\s<>\"'\\;]+\.[^@\s<>\"'\\;]+$")


@dataclass(frozen=True)
class ResolvedRecipient:
    employee_id: str
    full_name: str
    work_email: str
    department: str
    job_title: str
    resolution_method: Literal["employee_id", "employee_name", "department_head", "external_mock"]
    authorized: bool


class RecipientResolutionService:
    def __init__(self, dataset: WorkplaceDataset | None = None):
        self.dataset = dataset if dataset is not None else load_workplace_dataset()

    def resolve(self, *, recipient_name: str | None = None, recipient_email: str | None = None,
                employee_id: str | None = None, department_name: str | None = None,
                department_head: bool = False, authorized_employee_ids: set[str] | None = None) -> ResolvedRecipient:
        if self.dataset is None:
            raise UnknownRecipientError("Workplace directory is unavailable.")
        employees = list(self.dataset.employees)
        method: Literal["employee_id", "employee_name", "department_head"]
        matches: list[dict]
        if department_head:
            if not department_name:
                raise RecipientResolutionError("Specify the department to resolve its head.")
            depts = [d for d in self.dataset.departments if d.get("department_name", "").casefold() == department_name.casefold()]
            if len(depts) != 1 or not depts[0].get("head"):
                raise UnknownRecipientError("No verified department head was found.")
            head = depts[0]["head"]
            matches = [e for e in employees if e.get("name", "").casefold() == head.casefold()]
            method = "department_head"
        elif employee_id:
            matches = [e for e in employees if e.get("employee_id", "").casefold() == employee_id.casefold()]
            if not matches and recipient_email:
                cleaned_email = recipient_email.strip()
                if len(cleaned_email) <= 254 and _EXTERNAL_EMAIL_RE.match(cleaned_email):
                    display_name = (
                        recipient_name.strip()
                        if recipient_name and recipient_name.strip()
                        else cleaned_email.split("@", 1)[0]
                    )
                    return ResolvedRecipient(
                        employee_id="EXTERNAL-MOCK",
                        full_name=display_name,
                        work_email=cleaned_email.lower(),
                        department="External (Mock Only)",
                        job_title="External Mock Recipient",
                        resolution_method="external_mock",
                        authorized=True,
                    )
            method = "employee_id"
        elif recipient_name:
            query = recipient_name.strip().casefold()
            matches = [e for e in employees if e.get("name", "").casefold() == query]
            if not matches:
                matches = [e for e in employees if query in e.get("name", "").casefold()]
            if not matches and recipient_email:
                cleaned_email = recipient_email.strip()
                if len(cleaned_email) <= 254 and _EXTERNAL_EMAIL_RE.match(cleaned_email):
                    return ResolvedRecipient(
                        employee_id="EXTERNAL-MOCK",
                        full_name=recipient_name.strip(),
                        work_email=cleaned_email.lower(),
                        department="External (Mock Only)",
                        job_title="External Mock Recipient",
                        resolution_method="external_mock",
                        authorized=True,
                    )
            method = "employee_name"
        elif recipient_email:
            cleaned_email = recipient_email.strip()
            matches = [e for e in employees if e.get("email", "").casefold() == cleaned_email.casefold()]
            if not matches:
                if len(cleaned_email) <= 254 and _EXTERNAL_EMAIL_RE.match(cleaned_email):
                    display_name = (
                        recipient_name.strip()
                        if recipient_name and recipient_name.strip()
                        else cleaned_email.split("@", 1)[0]
                    )
                    return ResolvedRecipient(
                        employee_id="EXTERNAL-MOCK",
                        full_name=display_name,
                        work_email=cleaned_email.lower(),
                        department="External (Mock Only)",
                        job_title="External Mock Recipient",
                        resolution_method="external_mock",
                        authorized=True,
                    )
            method = "employee_name"
        else:
            raise RecipientResolutionError("Specify a recipient name or employee ID.")
        if not matches:
            raise UnknownRecipientError("No matching employee exists in the workplace directory.")
        if len(matches) != 1:
            raise AmbiguousRecipientError([e.get("name", "") for e in matches])
        employee = matches[0]
        address = employee.get("email")
        if not address:
            raise RecipientEmailMissingError("The verified employee record has no work email address.")
        if recipient_email and address.casefold() != recipient_email.casefold():
            raise UnknownRecipientError("The supplied email does not match the verified employee record.")
        permitted = authorized_employee_ids is None or employee.get("employee_id") in authorized_employee_ids
        if not permitted:
            raise PermissionError("The requester is not authorized to email this employee.")
        return ResolvedRecipient(employee_id=employee["employee_id"], full_name=employee["name"], work_email=address,
            department=employee.get("department", ""), job_title=employee.get("role", ""), resolution_method=method, authorized=True)
