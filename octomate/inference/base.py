"""Runtime extensions shared by Octomate's Pydantic AI adapters."""

from collections.abc import Mapping
from types import MappingProxyType

from pydantic_ai.models import Model as AIModel
from pydantic_ai.providers import Provider as AIProvider

from octomate.types.model import ModelMeta, ModelName
from octomate.types.providers import ApiFormat


class Provider[Client](AIProvider[Client]):
    """An SDK provider with the model choices of one configured endpoint."""

    # Registry identity. Several configured endpoints can share the SDK's name.
    key: str
    api_format: ApiFormat
    models: Mapping[ModelName, ModelMeta] = MappingProxyType({})
    default_model: ModelName | None = None


class Model[Client](AIModel[Client]):
    """An SDK model with the capabilities advertised by its provider."""

    @property
    def meta(self) -> ModelMeta:
        provider = self.provider
        if isinstance(provider, Provider) and self.model_name in provider.models:
            return provider.models[self.model_name]
        return ModelMeta.from_model(self)
