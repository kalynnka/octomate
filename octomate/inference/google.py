from google.genai import Client
from pydantic_ai.models.google import GoogleModel as AIGoogleModel
from pydantic_ai.providers.google import GoogleProvider as AIGoogleProvider
from pydantic_ai.providers.google_cloud import (
    GoogleCloudProvider as AIGoogleCloudProvider,
)

from octomate.inference.base import Model, Provider


class GoogleProvider(AIGoogleProvider, Provider[Client]): ...


class GoogleCloudProvider(AIGoogleCloudProvider, Provider[Client]): ...


class GoogleModel(AIGoogleModel, Model[Client]): ...
