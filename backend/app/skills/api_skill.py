"""API skill retrieving external CRM customer profiles and recent activity."""

from collections.abc import Mapping
from types import MappingProxyType

from pydantic import BaseModel, ValidationError

from app.intent.schemas import IntentName
from app.mcp.exceptions import MCPBackpressureError
from app.skills.base import BaseSkill, SkillExecutionError
from app.skills.providers.protocols import APIDataProvider
from app.skills.schemas import (
    APISkillInput,
    APISkillOutput,
    CustomerActivityRecord,
    CustomerProfileRecord,
    ExecutionContext,
    SkillOperationSpec,
    SkillResult,
)


class APISkill(BaseSkill):
    """Skill for querying external REST/CRM endpoints via an APIDataProvider."""

    _OPERATIONS: dict[IntentName, SkillOperationSpec] = {
        IntentName.GET_CUSTOMER_ACTIVITY: SkillOperationSpec(
            operation="get_customer_activity",
            entity_arg_map={
                "customer_name": "customer_name",
                "customer_id": "customer_id",
                "time_period": "time_period",
            },
        )
    }

    def __init__(self, provider: APIDataProvider) -> None:
        self._provider = provider

    @property
    def name(self) -> str:
        return "api"

    @property
    def description(self) -> str:
        return "Query approved external CRM/REST APIs for customer profile and activity data."

    @property
    def supported_intents(self) -> tuple[IntentName, ...]:
        return tuple(self._OPERATIONS.keys())

    @property
    def operations(self) -> Mapping[IntentName, SkillOperationSpec]:
        return MappingProxyType(self._OPERATIONS)

    @property
    def required_permissions(self) -> tuple[str, ...]:
        return ("api:read",)

    @property
    def input_schema(self) -> type[BaseModel]:
        return APISkillInput

    @property
    def output_schema(self) -> type[BaseModel]:
        return APISkillOutput

    async def execute(
        self,
        skill_input: BaseModel,
        context: ExecutionContext,
    ) -> SkillResult:
        """Validate input, call the CRM API provider, and validate typed output."""
        del context
        try:
            validated_input = APISkillInput.model_validate(skill_input)
        except MCPBackpressureError:
            raise
        except ValidationError as exc:
            raise SkillExecutionError("Invalid API skill input parameters.") from exc

        try:
            raw = await self._provider.get_customer_activity(
                customer_name=validated_input.customer_name,
                customer_id=validated_input.customer_id,
                time_period=validated_input.time_period,
            )
            raw_customer = raw.get("customer")
            customer = (
                CustomerProfileRecord.model_validate(raw_customer)
                if raw_customer is not None
                else None
            )
            activities = [
                CustomerActivityRecord.model_validate(item)
                for item in raw.get("activities", [])
            ]
            sources = ["synthetic_demo_crm_api:customers"] if customer is not None else []
            output = APISkillOutput(
                operation=validated_input.operation,
                customer=customer,
                activities=activities,
                sources=sources,
            )
        except MCPBackpressureError:
            raise
        except ValidationError as exc:
            raise SkillExecutionError("API provider returned invalid customer schema.") from exc
        except Exception as exc:  # noqa: BLE001
            raise SkillExecutionError("External API provider call failed.") from exc

        summary = (
            f"Retrieved synthetic CRM profile for '{customer.customer_name}' "
            f"with {len(activities)} recent activity item(s)."
            if customer is not None
            else "No matching synthetic CRM customer record found."
        )
        return SkillResult(
            skill_name=self.name,
            operation=validated_input.operation,
            summary=summary,
            data=output.model_dump(mode="json"),
            sources=output.sources,
            is_synthetic=output.is_synthetic,
        )
