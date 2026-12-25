"""Registered users and the channel profiles they own."""

from __future__ import annotations

from typing import Annotated, Literal

from arcanus import (
    BaseTransmuter,
    Identity,
    Relation,
    RelationCollection,
    Relationships,
)
from pydantic import (
    UUID7,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    with_config,
)
from typing_extensions import TypedDict
from uuid_utils.compat import uuid7

from octomate.config.agents.common import AgentRouteModelName
from octomate.config.habitat import HabitatMode, HabitatName
from octomate.config.providers import ProviderName
from octomate.models.user import LocalOwner as LocalOwnerModel
from octomate.models.user import User as UserModel
from octomate.models.user import UserProfile as UserProfileModel
from octomate.schemas.base import sqlalchemy_materia
from octomate.schemas.mcp import McpServerSummary

# Placeholder channel_user_id for a profile with no real channel identity — an
# agent's display shim, an unenriched default. "0" is the value the field has
# always defaulted to; no platform issues it as a real id.
ANONYMOUS_CHANNEL_USER_ID = "0"


@sqlalchemy_materia.bless(UserProfileModel)
class UserProfile(BaseTransmuter):
    """An observed channel identity and the boundary channel-profile shape.

    Persisted profiles belong to a registered ``User`` or remain ownerless
    visitors. Ephemeral channel snapshots also have no owner; ``UserManager``
    stamps their channel id and resolves ownership from the registry row.
    """

    model_config = ConfigDict(
        validate_by_alias=True,
        validate_by_name=True,
        extra="ignore",
        coerce_numbers_to_str=True,
        from_attributes=True,
    )

    id: Annotated[UUID7, Identity] = Field(default_factory=uuid7, frozen=True)
    channel_tentacle_id: str = Field(
        default="",
        description=(
            "The channel this identity lives on; empty on ephemeral boundary "
            "instances, stamped by UserManager at persist time."
        ),
    )
    channel_user_id: str = ANONYMOUS_CHANNEL_USER_ID
    name: str = ""
    nickname: str | None = None
    gender: str | None = None
    age: int | None = None
    title: str | None = None

    user_id: UUID7 | None = Field(
        default=None,
        description=(
            "The registered owning User; None for ephemeral snapshots and "
            "persisted visitor profiles."
        ),
    )
    user: Relation[User | None] = Field(
        default_factory=Relation,
        frozen=True,
        exclude=True,
        description="The optional registered owner, eagerly loaded.",
    )


class HabitatPreferences(BaseModel, extra="allow", validate_assignment=True):
    name: HabitatName = Field(frozen=True)
    mode: HabitatMode = Field(frozen=True)


@with_config(ConfigDict(extra="allow"))
class AgentPreferences(TypedDict, total=False):
    model: AgentRouteModelName
    permission_mode: Annotated[str, Field(min_length=1)]
    efforts: dict[AgentRouteModelName, Annotated[str, Field(min_length=1)]]
    provider: ProviderName
    habitat: HabitatPreferences


type AgentPreferenceMap = dict[str, AgentPreferences]


@with_config(ConfigDict(extra="allow"))
class UserPreferences(TypedDict, total=False):
    agent: Annotated[str, Field(min_length=1)]
    agents: AgentPreferenceMap


@sqlalchemy_materia.bless(UserModel)
class User(BaseTransmuter):
    """A registered human across channels."""

    model_config = ConfigDict(
        from_attributes=True, json_schema_serialization_defaults_required=True
    )

    id: Annotated[UUID7, Identity] = Field(default_factory=uuid7, frozen=True)
    username: str = Field(
        frozen=True,
        description="Stable username naming this human across sign-in and channels.",
    )
    name: str = Field(
        default="",
        description="Canonical display name the agent uses for this human.",
    )
    nickname: str | None = Field(
        default=None,
        description="A shorter, casual name for this human.",
    )
    preferences: UserPreferences = Field(
        default_factory=UserPreferences,
        exclude=True,
        repr=False,
        description="Private client preferences, available only through the preferences endpoint.",
    )
    password_hash: SecretStr | None = Field(
        default=None,
        exclude=True,
        repr=False,
        description="Argon2id password hash; None until local sign-in is enrolled.",
    )
    profiles: RelationCollection[UserProfile] = Relationships(exclude=True)


# `UserProfile.user` names `User`, which is declared below it, so the profile is
# incomplete until this runs. Subclasses inherit that, and a cold import of one —
# napcat's sender — fails to validate rather than to build.
UserProfile.model_rebuild()


@sqlalchemy_materia.bless(LocalOwnerModel)
class LocalOwner(BaseTransmuter):
    """The account bound to this installation for local authentication."""

    model_config = ConfigDict(from_attributes=True)

    id: Annotated[Literal[1], Identity] = Field(default=1, frozen=True)
    user_id: UUID7 = Field(frozen=True)


class ProfileInfo(BaseModel):
    """An account with its channel profiles and MCP installations."""

    user: User
    profiles: list[UserProfile] = Field(
        description="Every channel identity bound to this account."
    )
    mcps: list[McpServerSummary] = Field(
        description="This user's OAuth MCP installations and their authorization status."
    )
