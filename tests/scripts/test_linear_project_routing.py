import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
HELPER_PATH = ROOT / "scripts" / "linear_project_routing.py"
RUNNER_PATHS = (
    ROOT / "scripts" / "linear_kanban_bridge" / "linear_kanban_bridge_runner.py",
    ROOT / "scripts" / "linear_pipeline_loop" / "linear_pipeline_runner.py",
    ROOT / "scripts" / "linear_migration_loop" / "linear_swarm_runner.py",
)
WRAPPER_PATHS = (
    ROOT / "scripts" / "linear_kanban_bridge" / "run_maya_linear_kanban_bridge.sh",
    ROOT / "scripts" / "linear_pipeline_loop" / "run_maya_linear_pipeline_loop.sh",
    ROOT / "scripts" / "linear_migration_loop" / "run_maya_linear_loop.sh",
)


def load_helper():
    spec = importlib.util.spec_from_file_location("linear_project_routing_for_tests", HELPER_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Fix workspace/src/app/chat/page.tsx", "Workspace"),
        ("Update oc-platform/packages/service-api/src/index.ts", "Infrastructure"),
        ("Patch oc-platform/packages/oc-compute/src/worker.ts", "Infrastructure"),
        ("Repair oc-router/backend/internal/service/router.go", "OC Router"),
        ("Change OpenComputerV2/gateway/run.py", "Open Computer"),
        ("Adjust ui-tui/src/components/appChrome.tsx", "Open Computer"),
        ("Fix apps/desktop/src/main.ts", "Open Computer"),
    ],
)
def test_exact_owning_paths_route_to_their_live_projects(text, expected):
    routing = load_helper()

    decision = routing.route_linear_project(text)

    assert decision.project == expected
    assert decision.matched_by == "explicit_path"


def test_cross_repo_text_uses_first_explicit_owner_and_lists_dependencies():
    routing = load_helper()

    workspace_first = routing.route_linear_project(
        "Change workspace/src/app/auth.ts, then update oc-platform/packages/service-api/src/auth.ts."
    )
    infrastructure_first = routing.route_linear_project(
        "Change oc-platform/packages/service-api/src/auth.ts, then update workspace/src/app/auth.ts."
    )

    assert workspace_first.project == "Workspace"
    assert workspace_first.dependent_projects == ("Infrastructure",)
    assert infrastructure_first.project == "Infrastructure"
    assert infrastructure_first.dependent_projects == ("Workspace",)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("The frontend dashboard renders a blank conversation", "Workspace"),
        ("Cloud billing auth broke the VM lifecycle", "Infrastructure"),
        ("Provider account pool has no available accounts during capacity routing", "OC Router"),
        ("The MCP gateway and TUI lose agent state", "Open Computer"),
    ],
)
def test_ambiguous_symptoms_use_specific_domain_ownership(text, expected):
    routing = load_helper()

    assert routing.route_linear_project(text).project == expected


def test_default_route_is_open_computer():
    routing = load_helper()

    decision = routing.route_linear_project("Investigate this uncategorized engineering task")

    assert decision.project == "Open Computer"
    assert decision.matched_by == "fallback"
    assert decision.dependent_projects == ()


def test_explicit_override_wins_and_preserves_detected_dependency():
    routing = load_helper()

    decision = routing.route_linear_project(
        "Fix workspace/src/app/page.tsx",
        project_override="Infrastructure",
    )

    assert decision.project == "Infrastructure"
    assert decision.matched_by == "override"
    assert decision.dependent_projects == ("Workspace",)


def test_auto_override_uses_normal_routing():
    routing = load_helper()

    assert routing.route_linear_project("oc-router/router.go", project_override="auto").project == "OC Router"


def test_only_the_four_live_project_names_are_valid_overrides():
    routing = load_helper()

    assert routing.VALID_LINEAR_PROJECTS == (
        "Workspace",
        "Open Computer",
        "Infrastructure",
        "OC Router",
    )
    for project in routing.VALID_LINEAR_PROJECTS:
        assert routing.route_linear_project("workspace/src/app/page.tsx", project_override=project).project == project

    with pytest.raises(ValueError, match="valid Linear project"):
        routing.route_linear_project("task", project_override="Frontend")


@pytest.mark.parametrize("runner_path", RUNNER_PATHS)
def test_runner_imports_work_when_helper_is_copied_adjacent(tmp_path, runner_path):
    shutil.copy2(HELPER_PATH, tmp_path / HELPER_PATH.name)
    copied_runner = tmp_path / runner_path.name
    shutil.copy2(runner_path, copied_runner)

    completed = subprocess.run(
        [sys.executable, str(copied_runner), "--help"],
        cwd=tmp_path,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )

    assert completed.returncode == 0, completed.stdout
    assert "--project" in completed.stdout or "--linear-project" in completed.stdout


@pytest.mark.parametrize("wrapper_path", WRAPPER_PATHS)
def test_maya_wrapper_defaults_to_auto_and_copies_routing_helper(wrapper_path):
    wrapper = wrapper_path.read_text(encoding="utf-8")

    assert 'LINEAR_PROJECT="${LINEAR_PROJECT-auto}"' in wrapper
    assert 'LINEAR_PROJECT="${LINEAR_PROJECT:-Open Computer}"' in wrapper
    assert "linear_project_routing.py" in wrapper
    assert "$MAYA_HOST:$REMOTE_DIR/linear_project_routing.py" in wrapper
