"""Discord channel tentacle."""

from tentacles.discord.base import DiscordTentacle
from tentacles.discord.chromo import DiscordChromo
from tentacles.discord.ink import DiscordInk
from tentacles.discord.schema import DiscordOutboundMessage

__all__ = [
    "DiscordChromo",
    "DiscordInk",
    "DiscordOutboundMessage",
    "DiscordTentacle",
]
