"""Model identifiers and capabilities shared by configured and detected providers."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Annotated, Self, get_args

from pydantic import Field
from pydantic_ai.models import Model
from pydantic_ai.settings import ThinkingEffort
from typing_extensions import TypedDict

type ModelName = Annotated[str, Field(pattern=r"^\S+$")]
type AgentRouteModelName = Annotated[str, Field(min_length=1)]


class ModelPreferences(TypedDict, total=False):
    model: AgentRouteModelName
    efforts: dict[AgentRouteModelName, Annotated[str, Field(min_length=1)]]


@dataclass(frozen=True)
class ModelMeta:
    """A model's description and the reasoning controls its runtime accepts."""

    # Optional description supplied by the provider or SDK.
    description: str = ""
    # Selectable effort names in the runtime's vocabulary, ordered cheapest first.
    efforts: tuple[str, ...] = ()
    # Effective configured default; None leaves the choice to the runtime.
    default_effort: str | None = None

    def __post_init__(self) -> None:
        if self.default_effort is not None and self.default_effort not in self.efforts:
            raise ValueError("default_effort must be one of the model's efforts")

    def __str__(self) -> str:
        return f"[effort {'/'.join(self.efforts) or 'default'}] {self.description}"

    def check_effort(self, agent_id: str, model: ModelName, effort: str) -> None:
        if effort not in self.efforts:
            raise ValueError(
                f"{agent_id} ({model}) does not take effort {effort!r}; it supports "
                f"{'/'.join(self.efforts) or 'none'}"
            )

    @classmethod
    def from_model(cls, model: Model) -> Self:
        """Expose Pydantic AI's unified effort scale when the adapter supports it.

        These are runtime inputs, not native API effort names: Pydantic AI maps
        each level to the provider's supported effort or token budget.
        """
        efforts: tuple[str, ...] = (
            get_args(ThinkingEffort)
            if model.profile.get("supports_thinking", False)
            or model.profile.get("thinking_always_enabled", False)
            else ()
        )
        thinking = (model.settings or {}).get("thinking")
        return cls(
            description=model.model_name,
            efforts=efforts,
            default_effort=thinking
            if isinstance(thinking, str) and thinking in efforts
            else None,
        )


@dataclass(frozen=True, slots=True)
class ModelCatalog:
    """Public routes for one provider selection, independent of its SDK client."""

    models: Mapping[ModelName, ModelMeta]
    # An SDK may report a default outside the list it advertises.
    default_model: ModelName | None = None
    # Leave the model unspecified for SDKs that choose it themselves.
    requires_model: bool = field(default=False, kw_only=True)
    # Configured IDs are opaque, including any colons after the provider prefix.
    namespace: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "models", MappingProxyType(dict(self.models)))

    @property
    def defaults(self) -> ModelPreferences:
        defaults = ModelPreferences()
        if self.requires_model and self.default_model is not None:
            defaults["model"] = self.default_model
        efforts = {
            name: meta.default_effort
            for name, meta in self.models.items()
            if meta.default_effort is not None
        }
        if efforts:
            defaults["efforts"] = efforts
        return defaults

    def select(self, agent_id: str, name: str | None = None) -> ModelName | None:
        """Validate a requested route and preserve SDK-managed defaults."""
        if name is None and not self.requires_model:
            return None
        if not self.models:
            raise ValueError(f"agent {agent_id!r} has no available model catalog")
        if name is None:
            return self.default_model
        route = self.resolve(name)
        if route is None:
            raise ValueError(
                f"agent {agent_id!r} does not serve model {name!r} with an unambiguous provider"
            )
        return route

    def resolve(self, name: str) -> ModelName | None:
        if name in self.models:
            return name
        if self.namespace is not None:
            route = f"{self.namespace}:{name}"
            return route if route in self.models else None
        if not name or ":" in name:
            return None
        matches = [route for route in self.models if route.partition(":")[2] == name]
        return matches[0] if len(matches) == 1 else None
