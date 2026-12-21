"""NapCat (OneBot) channel tentacle."""

from tentacles.napcat.base import NapcatTentacle
from tentacles.napcat.chromo import NapcatChromo
from tentacles.napcat.ink import NapcatInk
from tentacles.napcat.schema import (
    NapcatOutboundMessage,
    NapcatUserProfile,
)

__all__ = [
    "NapcatChromo",
    "NapcatInk",
    "NapcatOutboundMessage",
    "NapcatTentacle",
    "NapcatUserProfile",
]
