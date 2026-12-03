"""GitHub MCP preset using each owner's connection."""

from dataclasses import dataclass, field

from octomate.tentacles.mcp import OAuthMcpTentacle


@dataclass
class GithubTentacle(OAuthMcpTentacle):
    """Offer configured GitHub MCP connections."""

    label: str = field(default="GitHub", init=False)
    upstream: str = field(default="https://api.githubcopilot.com/mcp", init=False)
    instructions: str = field(
        default="Use the installing user's GitHub account and granted repository access.",
        init=False,
    )

    @property
    def serving(self) -> bool:
        return self.id in self.octomate.oauth.connectors
