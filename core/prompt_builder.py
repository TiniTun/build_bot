"""Prompt builder that assembles system prompt from layers."""

from utils.config import Config


from pathlib import Path

from core.cron_loader import CronDef


from datetime import datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo


if TYPE_CHECKING:
    from core.context import SharedContext
    from core.events import EventSource
    from core.session_state import SessionState


class PromptBuilder:
    """Assembles system prompt from layered sources."""

    def __init__(self, context: "SharedContext"):
        self.context = context

    def build(self, state: "SessionState") -> str:
        """Build the full system prompt from layers."""
        layers: list = []

        # Layer 1: Identity
        layers.append(state.agent.agent_def.agent_md)

        # Layer 2: Soul (optional)
        if state.agent.agent_def.soul_md:
            layers.append(f"## Personality\n\n{state.agent.agent_def.soul_md}")

        # Layer 3: Bootstrap context
        bootstrap = self._load_bootstrap_context()
        if bootstrap:
            layers.append(bootstrap)

        # Layer 4: Runtime context
        layers.append(
            self._build_return_context(
                agent_id=state.agent.agent_def.id,
                timestamp=self._now(),
            )
        )

        # Layer 5: Opt-in MCP server guidance (untrusted, clearly delimited)
        mcp_layer = self._build_mcp_instructions(state)
        if mcp_layer:
            layers.append(mcp_layer)

        # Layer 6: Channel hint
        layers.append(self._build_channel_hint(state.source))

        return "\n\n".join(layers)

    def _build_mcp_instructions(self, state: "SessionState") -> str:
        """Server-supplied usage guidance, only for servers that opted in."""
        from tools.mcp_tools import build_mcp_instructions_layer

        return build_mcp_instructions_layer(self.context, state.agent.agent_def)

    def _substitute_paths(self, text: str) -> str:
        """Replace {{placeholder}} tokens with resolved config paths."""
        cfg: Config = self.context.config
        replacements: dict[str, str] = {
            "{{workspace}}": str(cfg.workspace),
            "{{skills_path}}": str(cfg.skills_path),
            "{{crons_path}}": str(cfg.crons_path),
            "{{memories_path}}": str(cfg.memories_path),
            "{{agents_path}}": str(cfg.agents_path),
        }
        for placeholder, value in replacements.items():
            text = text.replace(placeholder, value)
        return text

    def _load_bootstrap_context(self) -> str:
        """Load BOOTSTRAP.md + AGENTS.md + cron list."""
        parts: list = []

        bootstrap_path: Path = self.context.config.workspace / "BOOTSTRAP.md"
        if bootstrap_path.exists():
            parts.append(self._substitute_paths(bootstrap_path.read_text().strip()))

        agents_path: Path = self.context.config.workspace / "AGENTS.md"
        if agents_path.exists():
            parts.append(self._substitute_paths(agents_path.read_text().strip()))

        # Dynamic cron list
        cron_list: str = self._format_cron_list()
        if cron_list:
            parts.append(cron_list)

        return "\n\n".join(parts)

    def _format_cron_list(self) -> str:
        """Format crons as markdown list."""
        crons: list[CronDef] = self.context.cron_loader.discover_crons()
        if not crons:
            return ""

        lines: list[str] = ["## Scheduled Tasks\n"]
        for cron in crons:
            lines.append(f"- **{cron.name}**: {cron.description}")
        return "\n".join(lines)

    def _now(self) -> datetime:
        """Current time in the configured timezone (the clock cron runs on).

        Without a configured timezone this stays the host's naive local time.
        """
        timezone = self.context.config.timezone
        if timezone:
            return datetime.now(ZoneInfo(timezone)).replace(microsecond=0)
        return datetime.now()

    def _build_return_context(self, agent_id: str, timestamp: datetime) -> str:
        """Build runtime info section."""
        lines = [f"Agent: {agent_id}", f"Time: {timestamp.isoformat()}"]
        timezone = self.context.config.timezone
        if timezone:
            lines.append(f"Timezone: {timezone}")
        return "## Runtime\n\n" + "\n".join(lines)

    def _build_channel_hint(self, source: "EventSource") -> str:
        """Build platform hint."""
        if source.is_cron:
            return "You are running as a background cron job. Your response will not be sent to user directly."
        if source.is_agent:
            return "You are running as a dispatched subagent. Your response will be sent to main agent."
        elif source.is_platform:
            if source.platform_name == "device":
                return (
                    "You are responding via device: a small e-paper screen. Reply in plain text "
                    "with no markdown or tables, in at most 3 short sentences unless asked for more."
                )
            return f"You are responding via {source.platform_name}."
        else:
            raise ValueError(f"Unknown source type: {source}")
