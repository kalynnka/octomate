from botocore.client import BaseClient
from pydantic_ai.models.bedrock import BedrockConverseModel as AIBedrockConverseModel
from pydantic_ai.providers.bedrock import BedrockProvider as AIBedrockProvider

from octomate.inference.base import Model, Provider


class BedrockProvider(AIBedrockProvider, Provider[BaseClient]): ...


class BedrockConverseModel(AIBedrockConverseModel, Model[BaseClient]): ...
