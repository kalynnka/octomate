"""Metadata served by an agent's model catalog."""

from dataclasses import dataclass
from typing import Self, get_args

from pydantic_ai.models import Model
from pydantic_ai.settings import ThinkingEffort


@dataclass(frozen=True)
class ModelMeta:
    """A model's description and the reasoning controls its runtime accepts."""

    # Runtime description, or the model name when none is supplied.
    description: str
    # Selectable effort names in the runtime's vocabulary, ordered cheapest first.
    efforts: tuple[str, ...] = ()
    # Effective configured default; None leaves the choice to the runtime.
    default_effort: str | None = None

    def __str__(self) -> str:
        return f"[effort {'/'.join(self.efforts) or 'default'}] {self.description}"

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
