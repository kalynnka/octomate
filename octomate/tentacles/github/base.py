"""GitHub repository integration using each owner's selected MCP connection."""

from dataclasses import dataclass, field

from octomate.tentacles.github.ink import GithubInk
from octomate.tentacles.mcp import OAuthMcpTentacle


@dataclass
class GithubTentacle(OAuthMcpTentacle):
    """Offer configured GitHub MCP connections and own repository transport."""

    label: str = field(default="GitHub", init=False)
    upstream: str = field(default="https://api.githubcopilot.com/mcp", init=False)
    instructions: str = field(
        default="Use the installing user's GitHub account and granted repository access.",
        init=False,
    )

    ink: GithubInk = field(init=False)

    def __post_init__(self) -> None:
        self.ink = GithubInk(self.octomate.oauth, endpoint=GithubTentacle.upstream)

    @property
    def serving(self) -> bool:
        return self.id in self.octomate.oauth.connectors
