"""Resolve OpenClaw Skill destinations using its trusted runtime configuration."""
from pathlib import Path

from ...skill_installation import SkillInstallerMixin


class SkillManagementMixin(SkillInstallerMixin):
    def _skill_agent_workspace(self, agent_name: str) -> Path:
        config = self._load_config()
        agents = config.get("agents", {})
        if not isinstance(agents, dict):
            raise ValueError("Config agents must be an object")
        entries = agents.get("list", [])
        if not isinstance(entries, list):
            raise ValueError("Config agents.list must be an array")
        agent = next(
            (item for item in entries if isinstance(item, dict) and item.get("id") == agent_name),
            None,
        )
        # OpenClaw also supports a single implicit main agent with only defaults.
        if agent is None and not (agent_name == "main" and not entries):
            raise FileNotFoundError(f"Agent not found: {agent_name}")
        workspace_value = agent.get("workspace") if agent is not None else None
        if not workspace_value and agent_name == "main":
            defaults = agents.get("defaults", {})
            if isinstance(defaults, dict):
                workspace_value = defaults.get("workspace")
        if not isinstance(workspace_value, str) or not workspace_value.strip():
            raise ValueError(f"Agent '{agent_name}' has no configured workspace")
        workspace = Path(workspace_value).expanduser()
        if not workspace.is_absolute():
            raise ValueError(f"Agent '{agent_name}' workspace must be absolute or start with ~")
        workspace = workspace.resolve()
        if not workspace.is_dir():
            raise FileNotFoundError(f"Agent workspace not found: {workspace}")
        return workspace
