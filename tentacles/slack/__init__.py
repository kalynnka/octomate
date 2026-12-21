"""Slack channel tentacle."""

from tentacles.slack.base import SlackTentacle
from tentacles.slack.chromo import SlackChromo
from tentacles.slack.ink import SlackInk

__all__ = ["SlackChromo", "SlackInk", "SlackTentacle"]
