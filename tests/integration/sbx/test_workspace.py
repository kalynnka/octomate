"""Host agents execute tools inside a shared SBX workspace."""

import os
from contextlib import AsyncExitStack
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7

from octomate import Octomate
from octomate.config.base import OctomateConfig
from octomate.config.habitat import SbxHabitatConfig
from octomate.habitat.sbx import SbxHabitat
from octomate.schemas.habitat import InvocationScope
from octomate.schemas.thread import ThreadKey
from tentacles.codex.ink import CodexInk
from tests.integration.native_sandbox.runners import (
    ADDRESS,
    codex_runner,
    deepseek_runner,
)
from tests.integration.sbx import remove_sandbox
from tests.support.users import a_user, auth_config


@pytest.mark.timeout(300)
async def test_host_agents_share_only_guest_workspace(
    in_memory_engine: AsyncEngine,
    sbx_cleanup: AsyncExitStack,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = Octomate(config=OctomateConfig(auth=auth_config()))
    host.habitats.pools["native"] = replace(
        host.habitats.pool("native"),
        config=SbxHabitatConfig(
            image=os.environ["SBX_TEST_IMAGE"], modes=("workspace", "hosted")
        ),
    )
    owner = await a_user("workspace-owner")
    scope = InvocationScope(user_id=owner.id, conversation_id=uuid7())
    sandbox = host.habitats.pool("native").residence(scope).habitat
    assert isinstance(sandbox, SbxHabitat)
    sbx_cleanup.push_async_callback(remove_sandbox, sandbox)
    sbx_cleanup.push_async_callback(host.habitats.close)
    project = await host.projects.create(owner.id, name="shared")
    extra = await host.projects.create(owner.id, name="additional")
    thread = await host.threads.ensure(
        ThreadKey.model_validate(ADDRESS),
        project=project,
        additional_projects=[extra],
        owner_id=owner.id,
    )
    monkeypatch.setattr(
        CodexInk, "generate_thread_title", AsyncMock(return_value="Probe")
    )
    async with codex_runner(host, thread.id, tmp_path, owner_id=owner.id) as codex:
        result = await codex("shell", "printf workspace-proof > proof.txt && uname -s")
        assert "Linux" in result.text
        assert (sandbox.workspace_home / ".codex/sessions").is_dir()
        assert not (sandbox.host_home / ".codex/sessions").exists()
        assert not (sandbox.host_home / ".codex/auth.json").exists()
    projects = sandbox.host_path / "projects"
    sibling = projects / "sibling"
    sibling.mkdir()
    (sibling / "secret.txt").write_text("sibling-only")
    (projects / str(project.id) / "alias").symlink_to("../sibling")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "synthetic-host-only")
    async with deepseek_runner(
        host, thread.id, tmp_path, monkeypatch, owner_id=owner.id
    ) as deepseek:
        result = await deepseek("file", "proof.txt")
        assert "workspace-proof" in result.text
        outside = await deepseek("file", "alias/secret.txt")
        assert "sibling-only" not in outside.text
        shell = await deepseek(
            "shell",
            'test -z "$DEEPSEEK_API_KEY" && test ! -e /tmp/daemon.mjs '
            "&& test ! -w /usr/local/lib/octomate/dsh-exec-host.mjs "
            "&& test ! -r ../sibling/secret.txt "
            "&& test ! -r alias/secret.txt "
            f"&& printf extra-proof > ../{extra.id}/extra.txt && uname -s",
        )
        assert "Linux" in shell.text
        additional = await deepseek("file", f"../{extra.id}/extra.txt")
        assert "extra-proof" in additional.text
        assert (sandbox.workspace_home / ".dsh").is_dir()
        assert not (sandbox.host_home / ".dsh").exists()
