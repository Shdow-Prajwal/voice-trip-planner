"""The conversation layer: an agent that plans by calling MCP tools.

`api` talks MCP, `brain` decides what to do from real tool results, `voice` is the
optional speech edge, and `host` is the loop that connects them.
"""

from .api import AgentToolError, HttpApi, InProcessApi
from .brain import Brain

__all__ = ["AgentToolError", "HttpApi", "InProcessApi", "Brain"]
