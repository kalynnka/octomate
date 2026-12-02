"""ZCode command metadata shared by the core and its ACP bridge."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel


class ZcodeSlashCommand(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, frozen=True
    )

    name: str
    description: str
    source: Literal["builtin", "custom"] | None = None
    input_hint: str | None = None

    @property
    def command_id(self) -> str:
        return f"slash:{self.source}:{self.name}"


class ZcodeSkill(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, frozen=True
    )

    id: str
    name: str
    description: str
    path: str
    scope: Literal["workspace", "user", "plugin"]
    enabled: Literal[True]
    plugin_name: str | None = None

    @property
    def command_id(self) -> str:
        return f"skill:{self.id}"


class ZcodePresentation(BaseModel):
    slash_commands: list[ZcodeSlashCommand] = Field(alias="slashCommands")


class ZcodeSkills(BaseModel):
    authority: Literal["session", "workspace"]
    skills: list[ZcodeSkill]


class ZcodeCommands(BaseModel):
    presentation: ZcodePresentation
    skills: ZcodeSkills


class ZcodeCommandProbe(BaseModel):
    cwd: str
    session_id: str | None = Field(default=None, alias="sessionId")
