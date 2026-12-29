import io
import logging
import sys
import uuid

import pytest
from pydantic import SecretStr
from rich.console import Console
from rich.style import Style

from octomate import Octomate
from octomate.config.channels import FastapiChannelConfig
from octomate.tentacles.base import TentacleLogFormatter, TentacleLogHandler
from octomate.tentacles.fastapi.base import FastapiTentacle
from octomate.tentacles.mcp import BareMcpTentacle, OAuthMcpTentacle
from octomate.tentacles.trunkline import TrunklineTentacle
from tentacles.claude.base import ClaudeTentacle
from tentacles.codex.base import CodexTentacle
from tentacles.deepseek.base import DeepseekTentacle
from tentacles.discord.base import DiscordTentacle
from tentacles.inkling.base import InklingTentacle
from tentacles.lark.base import LarkTentacle
from tentacles.napcat.base import NapcatTentacle
from tentacles.slack.base import SlackTentacle


def test_tentacles_have_stable_brand_styles() -> None:
    assert (
        ClaudeTentacle.brand_color,
        CodexTentacle.brand_color,
        DeepseekTentacle.brand_color,
        DiscordTentacle.brand_color,
        InklingTentacle.brand_color,
        LarkTentacle.brand_color,
        NapcatTentacle.brand_color,
        SlackTentacle.brand_color,
        FastapiTentacle.brand_color,
        TrunklineTentacle.brand_color,
    ) == (
        Style(color="#D97757", bold=True),
        Style(color="#10A37F", bold=True),
        Style(color="#4D6BFE", bold=True),
        Style(color="#5865F2", bold=True),
        Style(color="#C29145", bold=True),
        Style(color="#666D82", bold=True),
        Style(color="#6A828B", bold=True),
        Style(color="#746576", bold=True),
        Style(color="#D4621A", bold=True),
        Style(color="#D4621A", bold=True),
    )


@pytest.mark.parametrize("mcp_first", [True, False])
@pytest.mark.parametrize("oauth", [True, False])
async def test_mcp_logs_do_not_claim_channel_logs(
    caplog: pytest.LogCaptureFixture, mcp_first: bool, oauth: bool
) -> None:
    octomate = Octomate()
    mcp = (
        OAuthMcpTentacle("github", octomate)
        if oauth
        else BareMcpTentacle(
            "linear_streamify",
            octomate,
            url="https://mcp.example/mcp",
            token=SecretStr("test"),
        )
    )
    channel = FastapiTentacle(
        "trunkline",
        octomate,
        config=FastapiChannelConfig(agents=["claude"]),
        managers=octomate.managers,
    )
    for tentacle in (mcp, channel) if mcp_first else (channel, mcp):
        octomate.connect(tentacle)

    with caplog.at_level(logging.INFO, logger="octomate.tentacles.channel"):
        await channel.probe()

    formatter = TentacleLogFormatter(octomate, colorize=False)
    assert (
        "[channel] Channel trunkline: probed as fastapi (FastAPI)"
        in formatter.format(caplog.records[-1])
    )
    assert octomate.log_tag("octomate.tentacles.fastapi.routers.threads") == (
        channel.id,
        channel.log_color,
    )
    assert octomate.log_tag("octomate.tentacles.mcp") == (mcp.id, mcp.log_color)
    assert octomate.log_tag("octomate.tentacles.feelers.output")[0] == "feelers"
    assert octomate.log_tag("tentacles.deepseek.process")[0] == "deepseek"
    colored = TentacleLogFormatter(octomate, colorize=True)
    record = logging.LogRecord(
        "octomate.tentacles.fastapi.routers.threads",
        logging.INFO,
        "",
        0,
        "ready",
        (),
        None,
    )
    assert channel.log_color is not None
    assert channel.log_color.render("[trunkline]") in colored.format(record)


def test_rich_handler_renders_one_traceback_without_locals() -> None:
    output = io.StringIO()
    handler = TentacleLogHandler(
        console=Console(file=output, width=120),
        show_time=False,
        show_level=False,
        show_path=False,
        rich_tracebacks=True,
        tracebacks_show_locals=False,
        tracebacks_max_frames=4,
    )
    handler.setFormatter(TentacleLogFormatter(Octomate(), colorize=False))
    secret = str(uuid.uuid4())
    try:
        raise RuntimeError("dsh startup failed")
    except RuntimeError:
        record = logging.LogRecord(
            "tentacles.deepseek.process",
            logging.ERROR,
            __file__,
            1,
            "Could not start dsh",
            (),
            sys.exc_info(),
        )
    handler.emit(record)
    rendered = output.getvalue()
    assert rendered.count("Traceback (most recent call last)") == 1
    assert rendered.count("RuntimeError: dsh startup failed") == 1
    assert "[deepseek] Could not start dsh" in rendered
    assert secret not in rendered
