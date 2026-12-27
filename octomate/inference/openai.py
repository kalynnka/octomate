from openai import AsyncOpenAI
from pydantic_ai.models.openai import OpenAIChatModel as AIOpenAIChatModel
from pydantic_ai.models.openai import OpenAIResponsesModel as AIOpenAIResponsesModel
from pydantic_ai.providers.deepseek import DeepSeekProvider as AIDeepSeekProvider
from pydantic_ai.providers.openai import OpenAIProvider as AIOpenAIProvider
from pydantic_ai.providers.openai_compatible import (
    OpenAICompatibleProvider as AIOpenAICompatibleProvider,
)

from octomate.inference.base import Model, Provider


class OpenAIProvider(AIOpenAIProvider, Provider[AsyncOpenAI]): ...


class OpenAICompatibleProvider(AIOpenAICompatibleProvider, Provider[AsyncOpenAI]): ...


class DeepSeekProvider(AIDeepSeekProvider, Provider[AsyncOpenAI]): ...


class OpenAIResponsesModel(AIOpenAIResponsesModel, Model[AsyncOpenAI]): ...


class OpenAIChatModel(AIOpenAIChatModel, Model[AsyncOpenAI]): ...
