"""Bulk historical conversation import for native DeepSeek (dsh) sessions."""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, Field

from octomate_cli.config import cli_settings
from octomate_cli.history import DiscoveredSession, ImportProgress, run_import
from octomate_cli.streaming import deepseek as deepseek_stream
from octomate_cli.tentacles.deepseek.config import (
    DEFAULT_DSH_URL,
    DSH_URL_ENV,
    dsh_home,
)
from octomate_cli.tentacles.deepseek.hooks import DEEPSEEK_HOOK_PATH, stream_url_for


class DshSessionItem(BaseModel):
    session_id: str = Field(alias="sessionId")
    updated_at: int = Field(alias="updatedAt")
    blank: bool = False
    origin: str | None = None
    parent_id: str | None = Field(default=None, alias="parentSessionId")
    cwd: str | None = None


class DshSessionList(BaseModel):
    items: list[DshSessionItem] = Field(default_factory=list)


def discover_sessions(
    client: deepseek_stream.DshHistoryClient,
    profile: Path,
    since: datetime | None,
) -> list[DiscoveredSession]:
    """List eligible DSH sessions from the local DSH gateway."""
    results = DshSessionList.model_validate(
        client.rpc("session/list", {"_request": {}})
    )
    cutoff_ms = since.timestamp() * 1000 if since is not None else None
    return [
        DiscoveredSession(
            agent="deepseek",
            session_id=item.session_id,
            path=profile / "sessions" / item.session_id,
            cwd=item.cwd or "",
            end_offset=0,
        )
        for item in results.items
        if not item.blank
        and not item.parent_id
        and item.origin != "subagent"
        and (cutoff_ms is None or item.updated_at >= cutoff_ms)
    ]


async def import_sessions(
    *,
    base_url: str,
    since: datetime | None,
    concurrency: int = 8,
    token: str | None = None,
    dsh_url: str | None = None,
    profile_dir: Path | None = None,
    on_progress: Callable[[ImportProgress], None] | None = None,
) -> ImportProgress:
    """Discover and stream local DeepSeek sessions concurrently from the DSH gateway."""
    profile = dsh_home(profile_dir)
    resolved_dsh_url = (
        dsh_url
        or os.environ.get(DSH_URL_ENV)
        or cli_settings().deepseek.url
        or DEFAULT_DSH_URL
    )
    stream_url = stream_url_for(base_url.rstrip("/") + DEEPSEEK_HOOK_PATH)
    client_holder: list[deepseek_stream.DshHistoryClient] = []

    async def discover() -> tuple[list[DiscoveredSession], int]:
        try:
            client = await asyncio.to_thread(
                deepseek_stream.DshHistoryClient, resolved_dsh_url
            )
            client_holder.append(client)
            found = await asyncio.to_thread(discover_sessions, client, profile, since)
            return found, 0
        except (
            deepseek_stream.DshCompatibilityError,
            OSError,
            ValueError,
        ) as error:
            print(
                f"octomate deepseek import unavailable: {error}",
                file=sys.stderr,
            )
            return [], 1

    async def stream(
        session: DiscoveredSession, on_frame: Callable[[int, int], None]
    ) -> None:
        await deepseek_stream.stream_session(
            stream_url,
            session.session_id,
            session.path,
            session.cwd,
            token,
            resolved_dsh_url,
            once=True,
            history=client_holder[0] if client_holder else None,
            on_frame=on_frame,
        )

    return await run_import(
        "deepseek",
        discover=discover,
        stream=stream,
        concurrency=concurrency,
        on_progress=on_progress,
    )
