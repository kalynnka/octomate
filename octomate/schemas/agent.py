"""What the host reports about a registered agent."""

from typing import NotRequired

from pydantic import BaseModel, Field
from typing_extensions import TypedDict

from octomate.config.agents import AgentRouteModelName
from octomate.config.providers import ProviderName
from octomate.schemas.triage import AgentRoute
from octomate.schemas.user import AgentPreferences, HabitatPreferences
from octomate.types.permissions import PermissionMode


class AgentChoice(BaseModel, frozen=True):
    habitat: HabitatPreferences
    provider: ProviderName | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class UnavailableChoice(AgentChoice):
    reason: str


class AgentCatalog(TypedDict):
    """Provider and habitat combinations that share the same model routes."""

    choices: set[AgentChoice]
    unavailable: set[UnavailableChoice]
    default_model: AgentRouteModelName | None
    routes: list[AgentRoute]


class AgentOptions(TypedDict):
    """Deployment default and valid execution choices for one registered agent."""

    default: AgentPreferences
    catalogs: list[AgentCatalog]
    # The detected provider's display name, never a credential override.
    agent_provider: NotRequired[str]
    # Providers chosen by the model, in catalog order, separate from user overrides.
    model_providers: NotRequired[list[str]]


class AgentInfo(BaseModel):
    """A registered agent as the host reports it: its routes, permission modes and
    live sessions."""

    id: str = Field(description="The registered agent tentacle's id.")
    icon_url: str | None = Field(
        default=None,
        description="Brand icon URL or absolute URL path; absent or unavailable icons "
        "are displayed as the agent's text name.",
    )
    description: str = Field(description="The agent's own capability blurb.")
    gateway: bool = Field(
        description="Whether this agent's driven turns offer the routing and "
        "project spells; the agent's own flag is the only switch."
    )
    default_model: AgentRouteModelName | None = Field(
        description="The catalog model used to inspect a new conversation's default "
        "capabilities; null when the harness has not reported its default. "
        "Omitting a model at execution still leaves the harness's selection intact."
    )
    permission_modes: tuple[PermissionMode, ...] = Field(
        description="Selectable permission modes in the agent's own vocabulary."
    )
    default_permission_mode: str | None = Field(
        description="The configured permission mode used when a conversation declares none."
    )
    routes: list[AgentRoute]
    driven_sessions: int = Field(
        description="Live runs this instance is driving on the agent's runtime."
    )
    native_sessions: int = Field(
        description="Native transcript streams currently attached to this agent — "
        "sessions someone else started that this instance is reading, not driving."
    )
