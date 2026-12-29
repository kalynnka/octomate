"""Import isolation and lazy loading for concrete tentacle implementations."""

from __future__ import annotations

import asyncio
import dataclasses
import importlib
import subprocess
import sys
from base64 import urlsafe_b64encode
from collections.abc import Sequence
from importlib.abc import MetaPathFinder
from importlib.machinery import ModuleSpec
from types import ModuleType
from typing import get_args

import pytest
from claude_agent_sdk import PermissionMode as ClaudeSdkPermissionMode
from openai_codex import CodexConfig as CodexSdkConfig
from openai_codex.generated.v2_all import ReasoningEffort as CodexSdkReasoningEffort
from pydantic import AnyHttpUrl, SecretStr, TypeAdapter
from pydantic_ai_harness.tool_output_limits import (
    TruncationStrategy as HarnessTruncationStrategy,
)
from sqlalchemy.ext.asyncio import AsyncEngine

from octomate import Octomate
from octomate.config import LarkChannelConfig, ProvidersConfig
from octomate.config.agents import (
    CodexReasoningEffort,
    CodexRuntimeConfig,
    TruncationStrategy,
)
from octomate.config.channels import LarkOAuthClientConfig
from octomate.database import async_session
from octomate.providers import ProviderRegistry
from octomate.schemas.mcp import McpInstallRequest
from octomate.schemas.oauth import OAuthConnection
from octomate.types.permissions import ClaudePermissionMode
from tentacles.lark import LarkTentacle
from tests.support.users import a_user

probe_result_adapter: TypeAdapter[dict[str, list[str]]] = TypeAdapter(
    dict[str, list[str]]
)

LAZY_TENTACLES = (
    "octomate.tentacles.acp.base",
    "octomate.tentacles.acp.broker",
    "octomate.tentacles.acp.routes",
    "octomate.tentacles.fastapi",
    "octomate.tentacles.github",
    "octomate.tentacles.trunkline",
    "tentacles.claude",
    "tentacles.codex",
    "tentacles.deepseek",
    "tentacles.discord",
    "tentacles.inkling",
    "tentacles.lark",
    "tentacles.napcat",
    "tentacles.slack",
)

TENTACLE_SDKS = (
    "acp",
    "anthropic",
    "boto3",
    "botocore",
    "claude_agent_sdk",
    "discord",
    "google.genai",
    "lark_oapi",
    "openai",
    "openai_codex",
    "pydantic_ai_harness",
    "slack_bolt",
)


def run_probe(script: str) -> dict[str, list[str]]:
    completed = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        check=True,
        text=True,
    )
    return probe_result_adapter.validate_json(completed.stdout)


def test_importing_core_and_app_loads_no_concrete_tentacles_or_sdks() -> None:
    loaded = run_probe(
        f"""
import json, sys
import octomate
import octomate.app

concrete = {LAZY_TENTACLES!r}
sdks = {TENTACLE_SDKS!r}
result = {{
    "tentacles": [
        name for name in concrete
        if any(m == name or m.startswith(name + ".") for m in sys.modules)
    ],
    "sdks": [
        sdk for sdk in sdks
        if any(m == sdk or m.startswith(sdk + ".") for m in sys.modules)
    ],
}}
print(json.dumps(result))
"""
    )
    assert loaded == {"tentacles": [], "sdks": []}


def test_build_tentacle_loads_only_configured_implementations() -> None:
    loaded = run_probe(
        f"""
import json, sys
from octomate import Octomate
from octomate.app import build_tentacle
from octomate.config import CodexConfig, OctomateConfig
from octomate.config.channels import FastapiChannelConfig

config = OctomateConfig(
    tentacles={{
        "codex": CodexConfig(),
        "api": FastapiChannelConfig(agents=["codex"]),
    }}
)
host = Octomate(config=config)
for tentacle_id, tentacle_config in config.tentacles.items():
    host.connect(build_tentacle(tentacle_id, tentacle_config, host))

concrete = {LAZY_TENTACLES!r}
sdks = {TENTACLE_SDKS!r}
result = {{
    "tentacles": [
        name for name in concrete
        if any(m == name or m.startswith(name + ".") for m in sys.modules)
    ],
    "sdks": [
        sdk for sdk in sdks
        if any(m == sdk or m.startswith(sdk + ".") for m in sys.modules)
    ],
}}
print(json.dumps(result))
"""
    )
    assert loaded["tentacles"] == ["octomate.tentacles.fastapi", "tentacles.codex"]
    assert loaded["sdks"] == ["openai_codex"]


def test_core_config_and_permission_types_match_sdk_contracts() -> None:
    assert get_args(ClaudePermissionMode) == get_args(ClaudeSdkPermissionMode)
    assert [member.value for member in CodexReasoningEffort] == [
        member.value for member in CodexSdkReasoningEffort
    ]
    assert set(CodexRuntimeConfig.model_fields) == {
        field.name for field in dataclasses.fields(CodexSdkConfig)
    }
    assert [member.value for member in TruncationStrategy] == [
        member.value for member in HarnessTruncationStrategy
    ]


async def test_lark_catalog_context_tracks_configured_mcp_tools(
    in_memory_engine: AsyncEngine,
) -> None:
    key = SecretStr(urlsafe_b64encode(bytes(range(32))).decode())
    host = Octomate(oauth_encryption_key=key)
    tentacle = host.connect(
        LarkTentacle(
            "lark",
            host,
            config=LarkChannelConfig(
                app_id="cli-dev",
                app_secret=SecretStr("app-secret"),
                agents=["inkling"],
                mcp=True,
                oauth=LarkOAuthClientConfig(),
                mcp_tools=["get-user"],
            ),
            managers=host.managers,
        )
    )
    try:
        user = await a_user("alice")
        installed = await host.mcp.install(
            user.id,
            McpInstallRequest(
                name="Feishu",
                namespace="personal/lark",
                url=AnyHttpUrl(tentacle.upstream),
                tentacle_id="lark",
            ),
        )
        async with async_session() as session:
            session.add(
                OAuthConnection(
                    user_id=user.id,
                    connector_id="lark",
                    mcp_id=installed.id,
                    status="active",
                    encrypted_tokens=b"token",
                )
            )
            await session.commit()
        before = await host.mcp.catalog_context(user, installed)
        tentacle.config.mcp_tools = ["get-user", "search-doc"]
        after = await host.mcp.catalog_context(user, installed)
        assert before != after
    finally:
        tentacle.ws_client._cache._cron.cancel()
        await asyncio.gather(tentacle.ws_client._cache._cron, return_exceptions=True)


class FailingImportFinder(MetaPathFinder):
    def __init__(self, target: str, error: ImportError) -> None:
        self.target = target
        self.error = error

    def find_spec(
        self,
        fullname: str,
        path: Sequence[str] | None,
        target: ModuleType | None = None,
    ) -> ModuleSpec | None:
        if fullname == self.target:
            raise self.error
        return None


def block_import(
    monkeypatch: pytest.MonkeyPatch, target: str, error: ImportError
) -> None:
    monkeypatch.delitem(sys.modules, target, raising=False)
    monkeypatch.setattr(
        sys, "meta_path", [FailingImportFinder(target, error), *sys.meta_path]
    )


def test_build_tentacle_reports_missing_optional_extra(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    application = importlib.import_module("octomate.app")
    block_import(
        monkeypatch,
        "tentacles.lark",
        ModuleNotFoundError("No module named 'lark_oapi'", name="lark_oapi"),
    )
    host = Octomate()
    config = LarkChannelConfig(
        app_id="cli-dev",
        app_secret=SecretStr("secret"),
        agents=["codex"],
    )
    with pytest.raises(ImportError, match=r"octomate\[lark\]"):
        application.build_tentacle("lark", config, host)


def test_build_tentacle_does_not_mask_internal_import_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    application = importlib.import_module("octomate.app")
    block_import(
        monkeypatch,
        "tentacles.lark",
        ModuleNotFoundError(
            "No module named 'tentacles.lark.broken'",
            name="tentacles.lark.broken",
        ),
    )
    host = Octomate()
    config = LarkChannelConfig(
        app_id="cli-dev",
        app_secret=SecretStr("secret"),
        agents=["codex"],
    )
    with pytest.raises(ModuleNotFoundError, match=r"tentacles\.lark\.broken") as exc:
        application.build_tentacle("lark", config, host)
    assert "octomate[lark]" not in str(exc.value)


def test_provider_registry_reports_missing_inkling_extra(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delitem(sys.modules, "octomate.inference.anthropic", raising=False)
    block_import(
        monkeypatch,
        "pydantic_ai.providers.anthropic",
        ImportError(
            'Please install the `anthropic` package — `pip install "pydantic-ai-slim[anthropic]"`'
        ),
    )
    registry = ProviderRegistry(ProvidersConfig())
    with pytest.raises(ImportError, match=r"octomate\[inkling\]"):
        registry.build_provider("anthropic")
