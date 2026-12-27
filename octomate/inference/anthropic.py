from pydantic_ai.models.anthropic import AnthropicModel as AIAnthropicModel
from pydantic_ai.providers.anthropic import AnthropicProvider as AIAnthropicProvider
from pydantic_ai.providers.anthropic import AsyncAnthropicClient

from octomate.inference.base import Model, Provider


class AnthropicProvider(AIAnthropicProvider, Provider[AsyncAnthropicClient]): ...


class AnthropicModel(AIAnthropicModel, Model[AsyncAnthropicClient]): ...
