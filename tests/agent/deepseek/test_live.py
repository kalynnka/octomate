"""Opt-in, keyless integration against an installed or built dsh.

DSH_TEST_EXECUTABLE=/path/to/apps/cli/lib/bin.js pytest tests/agent/deepseek/test_live.py
All settings, sessions, and tool execution are confined to pytest's temporary tree.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
from pathlib import Path
from urllib.parse import urlsplit

import httpx2
import pytest
from anyio.abc import ObjectSendStream
from arcanus.materia.sqlalchemy import selectinload
from octomate_cli.streaming.deepseek import DshHistoryClient, new_entries
from octomate_protocol.deepseek import (
    ErrResult,
    OkResult,
)
from pydantic import HttpUrl
from pydantic_ai import AgentRunResultEvent
from pydantic_ai.messages import FunctionToolResultEvent, PartStartEvent
from sqlalchemy.ext.asyncio import AsyncEngine
from uuid_utils.compat import uuid7
from websockets.asyncio.client import connect
from websockets.typing import Origin

from octomate import Octomate
from octomate.config.agents import DeepseekConfig
from octomate.database import async_session
from octomate.nerve import Impulse
from octomate.schemas.commands import CommandContext, CommandIntent, CommandResult
from octomate.schemas.compactions import Compaction
from octomate.schemas.conversation import ChannelAddress
from octomate.schemas.thread import ThreadKey
from octomate.schemas.user import UserProfile
from tentacles.deepseek import DeepseekTentacle
from tentacles.deepseek.base import DeepseekBridgeContext
from tentacles.deepseek.client import DeepseekApiClient
from tentacles.deepseek.process import DeepseekProcess
from tentacles.deepseek.tailer import DeepseekEventTailer
from tentacles.deepseek.wire import (
    ApprovalRequestedFrame,
    HistoryEntry,
    QuestionRequestedFrame,
)
from tests.support.invocations import invocation_for
from tests.support.nerve import publish_transcript


async def test_real_harness_drives_resumes_and_reads_native_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    in_memory_engine: AsyncEngine,
    tail_impulses: ObjectSendStream[Impulse],
) -> None:
    executable = os.environ.get("DSH_TEST_EXECUTABLE")
    if executable is None:
        pytest.skip("set DSH_TEST_EXECUTABLE to run the isolated dsh integration")
    resolver = await asyncio.create_subprocess_exec(
        "node",
        "--input-type=module",
        "--eval",
        "console.log(import.meta.resolve('@deepseek-ai/dsh-llm'))",
        cwd=(await asyncio.to_thread(Path(executable).resolve)).parent,
        stdout=asyncio.subprocess.PIPE,
    )
    module_url, _ = await resolver.communicate()
    assert resolver.returncode == 0
    for key in list(os.environ):
        if key.startswith(("DSH_", "DEEPSEEK_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("DSH_AGENTS_HOME", str(tmp_path / ".agents"))
    monkeypatch.setenv("DSH_TELEMETRY_DISABLED", "1")
    monkeypatch.setenv("NODE_NO_WARNINGS", "1")
    home = tmp_path / ".dsh"
    home.mkdir()
    (home / "settings.yaml").write_text(
        "agent-default-model:\n  provider: octomate-test\n  model: mock\n"
    )
    credentials = home / ".credentials.yaml"
    credentials.write_text("version: 1\nrefs:\n  OCTOMATE_DSH_TEST_TOKEN: synthetic\n")
    credentials.chmod(0o600)
    native_patch = "- insert:\n    - name: native-extension-must-not-load\n"
    (home / "cordis.patch.yml").write_text(native_patch)
    native_profile = home / "profiles" / "web"
    native_profile.mkdir(parents=True)
    (native_profile / "cordis.patch.yml").write_text(native_patch)
    plugin = tmp_path / "mock.mjs"
    plugin.write_text(
        (Path(__file__).parent / "fixtures/dsh_remote_mock.mjs")
        .read_text()
        .replace("__DSH_LLM_MODULE__", module_url.decode().strip())
    )
    patch = tmp_path / "patch.yml"
    patch.write_text(f"- insert:\n    - id: octomate-smoke\n      name: {plugin}\n")
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    octomate = Octomate()
    conversations = octomate.conversations
    tentacle = DeepseekTentacle(
        octomate,
        config=DeepseekConfig.model_validate(
            {
                "native": {
                    "executable": executable,
                    "port": port,
                    "dsh_home": home,
                },
                "extra_args": ["--patch", str(patch)],
            }
        ),
        deps=octomate.managers,
    )
    approvals: list[ApprovalRequestedFrame] = []
    questions: list[QuestionRequestedFrame] = []

    async def approve(
        context: DeepseekBridgeContext, frame: ApprovalRequestedFrame
    ) -> OkResult:
        approvals.append(frame)
        return OkResult(value="allowed-once")

    async def answer(
        context: DeepseekBridgeContext, frame: QuestionRequestedFrame
    ) -> OkResult:
        questions.append(frame)
        return OkResult(
            value={
                "answers": [
                    {"id": frame.questions[0].id, "selected": [], "custom": "continue"}
                ]
            }
        )

    monkeypatch.setattr(tentacle, "answer_approval", approve)
    monkeypatch.setattr(tentacle, "answer_questions", answer)
    address = ChannelAddress(
        channel_tentacle_id="im", chat_type="thread", chat_id="smoke", user_id="smoke"
    )
    thread = (await octomate.threads.ensure(address)).id
    async with asyncio.timeout(90), tentacle:
        async with (
            invocation_for(
                tentacle,
                conversation_address=address,
                thread_id=thread,
                model="octomate-test:mock",
            ) as invocation,
            tentacle.run_stream_events(
                "Test integration",
                conversation_address=address,
                invocation=invocation,
            ) as stream,
        ):
            events = [event async for event in stream]
        assert isinstance(events[-1], AgentRunResultEvent)
        assert events[-1].result.output == "Octomate Remote API works"
        assert any(isinstance(event, FunctionToolResultEvent) for event in events)
        assert any(isinstance(event, PartStartEvent) for event in events)
        assert events[-1].result.usage.output_tokens == 6
        conversation = await conversations.ensure(thread, agent_tentacle_id="deepseek")
        first_session = conversation.external_id
        assert first_session is not None
        assert conversation.name == "Test integration"
        stored_thread = await octomate.threads.get(thread, with_messages=False)
        assert stored_thread is not None
        assert stored_thread.title == conversation.name
        async with invocation_for(
            tentacle,
            conversation_address=address,
            thread_id=thread,
            model="octomate-test:mock",
        ) as invocation:
            resumed = await tentacle.run(
                "Continue. " + "Disposable integration context. " * 500,
                conversation_address=address,
                invocation=invocation,
            )
        assert resumed.output == "Octomate Remote API works"
        conversation = await conversations.get(conversation.id)
        assert conversation.external_id == first_session
        assert len(conversation.runs) == 2
        assert len(approvals) == 2
        assert len(questions) == 2
        assert all(frame.session_id == first_session for frame in approvals + questions)
        context = CommandContext(
            agent_id=tentacle.id,
            user_id=uuid7(),
            address=address,
            cwd=tmp_path,
            conversation=conversation,
        )
        catalog = await tentacle.discover_commands(context)
        compact = next(item for item in catalog.descriptors if item.name == "compact")
        async with invocation_for(
            tentacle,
            conversation_address=address,
            thread_id=thread,
            conversation_id=conversation.id,
        ) as prepared:
            outcomes = [
                item
                async for item in tentacle.execute_command(
                    context, CommandIntent(command_id=compact.id), invocation=prepared
                )
            ]
        assert isinstance(outcomes[-1], CommandResult), outcomes
        async with async_session() as session:
            [compaction] = await session.list(
                Compaction, options=[selectinload(Compaction["messages"])]
            )
        assert compaction.native_session_id == first_session
        assert compaction.trigger == "manual"
        assert len(compaction.messages) == 1
        summary = compaction.messages[0].message_text
        assert summary is not None
        assert "integration verified" in summary
        assert compaction.messages[0].run_id is None
        assert compaction.membership_complete
        assert [
            message.id
            for message in await conversations.effective_messages(conversation)
        ] == [compaction.messages[0].id, conversation.runs[-1].messages[-1].id]
        assert len((await conversations.get(conversation.id)).runs) == 2
        process = tentacle.ink.processes["core"]
        connection = await tentacle.ink.acquire()
        assert process.launch_token is not None
        monkeypatch.setenv("DSH_LAUNCH_TOKEN", process.launch_token.get_secret_value())
        history = await asyncio.to_thread(
            DshHistoryClient, str(connection.client.base_url)
        )
        records = await asyncio.to_thread(new_entries, history, first_session, 0)
        kinds = [
            event["type"]
            for entry in records
            if isinstance(event := entry.get("event"), dict)
        ]
        assert kinds.count("turn/end") == 2
        assert "tool/result" in kinds
        tailer = DeepseekEventTailer(
            agent_tentacle_id="deepseek",
            conversations=conversations,
            files=octomate.files,
            threads=octomate.threads,
            users=octomate.users,
        )
        state, _ = await tailer.attach_remote(
            first_session,
            home / "session.jsonl",
            str(tmp_path),
            UserProfile(channel_user_id="smoke", name="Smoke"),
            address=ThreadKey(
                channel_tentacle_id="deepseek",
                chat_type="thread",
                chat_id=first_session,
            ).address("smoke"),
            impulses=tail_impulses,
        )
        for record in records:
            await publish_transcript(
                state, tailer.feed_remote(state, HistoryEntry.model_validate(record))
            )
        assert state.conversation is not None
        assert state.conversation.name == conversation.name
        async with async_session() as session:
            assert await session.count(Compaction) == 1
        tailer.detach_remote(state)
        reader = DeepseekProcess(
            executable=executable,
            port=0,
            extra_args=["--patch", str(patch)],
            dsh_home=home,
            ready_timeout=60,
        )
        try:
            reader_url = await reader.start()
            assert reader.launch_token is not None
            async with DeepseekApiClient(
                reader_url,
                httpx2.AsyncClient(base_url=str(reader_url), trust_env=False),
            ) as reader_client:
                await reader_client.authenticate(reader.launch_token)
                with monkeypatch.context() as reader_env:
                    reader_env.setenv(
                        "DSH_LAUNCH_TOKEN", reader.launch_token.get_secret_value()
                    )
                    shared_history = await asyncio.to_thread(
                        DshHistoryClient, str(reader_url)
                    )
                    shared_records = await asyncio.to_thread(
                        new_entries, shared_history, first_session, 0
                    )
                    assert shared_records == records
                busy = await reader_client.remote(
                    "session/selectModel",
                    {
                        "request": {
                            "sessionId": first_session,
                            "provider": "octomate-test",
                            "model": "mock",
                        }
                    },
                )
                assert isinstance(busy, ErrResult)
                assert "already owned" in busy.error.message
        finally:
            await reader.stop()
        waiting = asyncio.Event()
        cancelled = asyncio.Event()

        async def wait_for_cancel(
            context: DeepseekBridgeContext, frame: QuestionRequestedFrame
        ) -> OkResult:
            waiting.set()
            try:
                await asyncio.Future[None]()
            finally:
                cancelled.set()
            raise AssertionError("The pending question should have been cancelled")

        monkeypatch.setattr(tentacle, "answer_questions", wait_for_cancel)

        async def run_running() -> None:
            async with invocation_for(
                tentacle, conversation_address=address, thread_id=thread
            ) as invocation:
                await tentacle.run(
                    "Cancel this turn",
                    conversation_address=address,
                    invocation=invocation,
                )

        running = asyncio.create_task(run_running())
        await asyncio.wait_for(waiting.wait(), 10)
        reply = await connection.client.remote(
            "session/cancel", {"request": {"sessionId": first_session}}
        )
        assert isinstance(reply, OkResult)
        await asyncio.wait_for(running, 10)
        await asyncio.wait_for(cancelled.wait(), 10)
        assert not connection.subscribers
        assert not tentacle.bridge_contexts
    assert not tentacle.ink.connections
    assert (home / "cordis.patch.yml").read_text() == native_patch
    assert (native_profile / "cordis.patch.yml").read_text() == native_patch
    assert "OCTOMATE_DSH_TEST_TOKEN: synthetic\n" in credentials.read_text()
    restarted_host = Octomate()
    restarted = DeepseekTentacle(
        restarted_host, config=tentacle.config, deps=restarted_host.managers
    )
    monkeypatch.setattr(restarted, "answer_approval", approve)
    monkeypatch.setattr(restarted, "answer_questions", answer)
    async with asyncio.timeout(90), restarted:
        async with invocation_for(
            restarted, conversation_address=address, thread_id=thread
        ) as invocation:
            result = await restarted.run(
                "Continue after restart",
                conversation_address=address,
                invocation=invocation,
            )
        assert result.output == "Octomate Remote API works"
        assert (await conversations.get(conversation.id)).external_id == first_session


async def test_real_harness_browser_login_through_a_trusted_proxy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    executable = os.environ.get("DSH_TEST_EXECUTABLE")
    if executable is None:
        pytest.skip("set DSH_TEST_EXECUTABLE to run the isolated dsh integration")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DSH_TELEMETRY_DISABLED", "1")
    for key in tuple(os.environ):
        if key.endswith("_API_KEY"):
            monkeypatch.delenv(key)
    authority = "dsh.example:8443"
    origin = f"https://{authority}"
    dsh = DeepseekProcess(
        executable=executable,
        port=0,
        extra_args=[],
        dsh_home=tmp_path / ".dsh",
        ready_timeout=60,
        browser_url=HttpUrl(origin),
    )
    caplog.set_level(logging.INFO, logger="tentacles.deepseek.process")
    try:
        base_url = await dsh.start()
        banners = [
            record.getMessage()
            for record in caplog.records
            if record.getMessage().startswith("dsh web: ")
        ]
        assert len(banners) == 1
        link = urlsplit(banners[0].removeprefix("dsh web: "))
        assert link.netloc == authority
        # Model the proxy's loopback connection while preserving browser Host/Origin.
        async with httpx2.AsyncClient(
            base_url=str(base_url),
            headers={"Host": authority, "Origin": origin},
            trust_env=False,
        ) as browser:
            assert (await browser.get("/")).status_code == 401
            login = await browser.get(f"/?{link.query}")
            assert login.status_code == 303
            assert login.url.join(login.headers["location"]) == browser.base_url
            assert (await browser.get("/")).status_code == 200
            request = {
                "type": "client-request",
                "rpcId": "browser-probe",
                "method": "settings/describe",
                "payload": {"args": {}},
            }
            assert (
                await browser.post("/api/settings/describe", json=request)
            ).status_code == 200
            rejected = await browser.post(
                "/api/settings/describe",
                json=request,
                headers={
                    "Host": "untrusted.example",
                    "Origin": "https://untrusted.example",
                },
            )
            assert rejected.status_code == 403
            cookie = login.headers["set-cookie"].split(";", 1)[0]
            async with connect(
                f"ws://{authority}/api/remote.mux",
                host="127.0.0.1",
                port=base_url.port,
                origin=Origin(origin),
                additional_headers={"Cookie": cookie},
                proxy=None,
            ) as socket:
                await socket.send(
                    json.dumps(
                        {
                            "type": "open",
                            "streamId": "$events",
                            "endpoint": "$events",
                            "payload": {"args": {}},
                        }
                    )
                )
                ready = json.loads(await asyncio.wait_for(socket.recv(), 10))
                assert ready["value"]["clientId"]
    finally:
        await dsh.stop()
