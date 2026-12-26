"""Create or update the planner agent on Sarvam Managed Agents and make it live (docs/design.md §8).

    uv run python -m scripts.deploy_agent

Idempotent: `sarvam.agents.apply` writes nothing when the spec is unchanged, else saves a new version and
deploys it. strict=True refuses if someone edited the agent in the dashboard. Never run at server start.
Put the printed agent ID in SARVAM_AGENT_ID.
"""

from pathlib import Path

from sarvam_managed_agents import (
    AgentSpec,
    FunctionTool,
    Limits,
    ModelSettings,
    Reasoning,
    SarvamManagedAgents,
    WebSearchTool,
    clarify,
)

from app.config import get_settings
from app.tools import TOOLS

INSTRUCTIONS = Path(__file__).resolve().parent.parent / "agents" / "planner.md"


def function_tool(name: str, model: type) -> FunctionTool:
    """A FunctionTool whose JSON Schema comes from our pydantic model, so the declaration and app/tools.py's
    validation can't drift. The function itself never runs here: our worker answers the calls."""
    tool = FunctionTool(lambda: None, name=name, description=" ".join((model.__doc__ or name).split()))
    # SDK 0.2.0 builds `parameters` from `_model` with its own clean-up; reuse that on our model.
    tool._model = model
    tool.parameters = tool._schema()
    return tool


def build_spec() -> AgentSpec:
    return AgentSpec(
        name="day-planner",  # kept: apply() finds the live agent by this name; a new name makes a new agent
        description="Plans a day in Indian languages and proposes restaurant bookings by phone.",
        instructions=INSTRUCTIONS.read_text(encoding="utf-8"),
        model="sarvam-105b",
        model_settings=ModelSettings(temperature=0.4, max_output_tokens=4000, reasoning=Reasoning("low")),
        limits=Limits(max_turns=12, max_tool_calls_per_turn=20, max_tokens_per_turn=200_000),
        # Listing tools writes all seven builtin_tools: web_search and clarify on, the rest off.
        tools=[WebSearchTool(), clarify(), *(function_tool(n, m) for n, (m, _) in TOOLS.items())],
        function_timeout=300,
    )


def main() -> None:
    with SarvamManagedAgents(api_key=get_settings().sarvam_api_key or None) as sarvam:
        result = sarvam.agents.apply(build_spec(), strict=True)
    print(f"{result.action}: agent_id={result.agent_id} version={result.version}")


if __name__ == "__main__":
    main()
