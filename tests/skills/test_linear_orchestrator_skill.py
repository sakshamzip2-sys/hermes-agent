from pathlib import Path

from agent.skill_utils import parse_frontmatter


REPO = Path(__file__).resolve().parents[2]
SKILL = REPO / "skills" / "autonomous-ai-agents" / "linear-orchestrator" / "SKILL.md"
SEED = REPO / "docs" / "linear" / "hermes-linear-orchestrator-seed.md"
AGENT_MD = REPO / "agent.md"


def test_linear_orchestrator_skill_frontmatter() -> None:
    content = SKILL.read_text(encoding="utf-8")
    frontmatter, body = parse_frontmatter(content)

    assert frontmatter["name"] == "linear-orchestrator"
    assert "Linear" in frontmatter["description"]
    assert "claude-code" in frontmatter["metadata"]["opencomputer"]["related_skills"]
    assert "codex" in frontmatter["metadata"]["opencomputer"]["related_skills"]
    assert "opencomputer-agent" in frontmatter["metadata"]["opencomputer"]["related_skills"]
    assert "oc mcp login linear" in body
    assert "mcp_linear_" in body


def test_linear_orchestrator_skill_pins_model_policy_and_visibility() -> None:
    text = SKILL.read_text(encoding="utf-8")

    for expected in [
        "claude-sonnet-5",
        "claude-haiku-4-5",
        "claude-opus-4-8",
        "agent.reasoning_effort: xhigh",
        "gpt-5.5-xhigh",
        "Hermes Kanban owns durable dispatch state",
        "Linear mirrors that state",
        "run_maya_linear_kanban_bridge.sh",
    ]:
        assert expected in text


def test_linear_seed_lists_current_goal_projects() -> None:
    text = SEED.read_text(encoding="utf-8")

    for expected in [
        "Hermes Linear Orchestration Foundation",
        "Router Model Policy",
        "Linear/Kanban Mirror Adapter",
        "Hermes Engineering Loop",
        "Authenticate Hermes Linear MCP on Maya",
        "Preserve Codex xhigh in OpenAI Messages dispatch",
    ]:
        assert expected in text


def test_agent_md_declares_linear_and_model_policy() -> None:
    text = AGENT_MD.read_text(encoding="utf-8")

    assert "Hermes Kanban is the source of truth" in text
    assert "Linear mirrors that state" in text
    assert "Maya is the production verification target" in text
    assert "claude-sonnet-5" in text
    assert "claude-haiku-4-5" in text
    assert "claude-opus-4-8" in text
    assert "gpt-5.5-xhigh" in text
