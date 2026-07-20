"""Coverage for the gateway cross-file registry isolation guard (ISS-COV).

Background
----------
``tests/gateway/conftest.py`` installs a module-scoped autouse guard that
snapshots the process-global ``tools.registry`` at FILE start and cleans it up
at FILE end. The original teardown deleted *every* key missing from that
snapshot — but the snapshot is usually taken while the registry is still EMPTY
(nothing has triggered ``discover_builtin_tools()`` yet). The first file that
built a real agent therefore populated the registry, and its teardown then wiped
all ~62-78 discovered built-ins for every LATER file in the same process.
Rediscovery cannot repair it: ``discover_builtin_tools()`` only re-imports
already-cached modules, so nothing re-registers.

65acfc5ef replaced the blanket delete with the surgical
``_registry_pollution_keys`` rule but shipped no test. These two tests pin it
from both ends:

1. ``TestRegistryPollutionKeys`` pins the RULE on the pure helper.
2. ``TestCrossFileRegistryIsolation`` pins the observable BEHAVIOUR by running
   two test files together in one process.

Why the second test must use a subprocess
-----------------------------------------
``scripts/run_tests.sh`` runs every test file in its own freshly-spawned
``python -m pytest <file>`` subprocess. That per-file isolation is exactly what
hides this leak class from CI in BOTH directions: the bug never reproduced in
CI, and a refactor back to a blanket delete would ship green. The only way to
observe cross-file registry pollution is to put both files in ONE pytest
process, which means spawning a child process from inside the suite.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.gateway.conftest import _registry_pollution_keys

REPO_ROOT = Path(__file__).resolve().parents[2]

# The pair that exposed the leak: test_api_server_toolset.py asserts the
# api_server default still contains ``terminal``, which only holds while
# ``resolve_toolset("terminal")`` stays a subset of the hermes-api-server
# composite; test_prompt_size.py needs the discovered built-ins to still be in
# the registry. Verified: 4 failed at the pre-fix base, 30 passed at HEAD.
_LEAK_PAIR = (
    "tests/gateway/test_api_server_toolset.py",
    "tests/hermes_cli/test_prompt_size.py",
)

# Module-level imports of the two files above. If an optional SDK is missing
# from a partial venv these fail to import, and the subprocess run would be a
# false red rather than a real regression.
_REQUIRED_IMPORTS = ("toolsets", "hermes_cli.prompt_size")


def _entry(toolset: str) -> SimpleNamespace:
    """A stand-in registry entry: the helper only reads ``.toolset``."""
    return SimpleNamespace(toolset=toolset)


class TestRegistryPollutionKeys:
    """Pin the rule: only tools that EXPAND a static toolset may be removed."""

    def test_only_static_toolset_expanding_keys_are_removed(self):
        # ``toolsets.py`` defines terminal statically as {terminal, process} and
        # web as {web_search, web_extract}. ``read_terminal`` is the Leak A
        # shape: discover_builtin_tools() injects it into the already-static
        # ``terminal`` toolset, so resolve_toolset("terminal") stops being a
        # subset of the hermes-api-server composite.
        current = {
            "terminal": _entry("terminal"),
            "process": _entry("terminal"),
            "read_terminal": _entry("terminal"),
            "web_search": _entry("web"),
            # A toolset that exists ONLY because a tool module registered it —
            # toolsets.py knows nothing about it, so it must be left alone.
            "oc_dynamic_tool": _entry("oc_test_dynamic_only_toolset"),
        }

        # The empty baseline is the exact condition that made the old blanket
        # delete catastrophic: a per-file snapshot taken before discovery.
        removed = _registry_pollution_keys(current, baseline={})

        assert removed == ["read_terminal"], (
            "only the key expanding a static toolset may be removed; a blanket "
            "delete against an empty baseline wipes the whole registry"
        )
        # Everything else survives — stated positively so a future refactor
        # cannot satisfy this test by removing more.
        survivors = set(current) - set(removed)
        assert survivors == {
            "terminal",
            "process",
            "web_search",
            "oc_dynamic_tool",
        }

    def test_keys_present_in_the_baseline_are_never_removed(self):
        current = {"read_terminal": _entry("terminal")}

        # Already in the snapshot ⇒ this file did not add it ⇒ not ours to drop.
        assert _registry_pollution_keys(current, baseline=dict(current)) == []


class TestCrossFileRegistryIsolation:
    """Pin the real fixed behaviour: two files, ONE pytest process."""

    @staticmethod
    def _skip_if_deps_missing():
        probe = subprocess.run(
            [sys.executable, "-c", "import " + ", ".join(_REQUIRED_IMPORTS)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=300,
        )
        if probe.returncode != 0:
            pytest.skip(
                "optional SDKs missing in this environment; the leak-pair run "
                f"would be a false red: {probe.stderr.strip()[-300:]}"
            )

    def test_registry_survives_a_file_boundary(self):
        self._skip_if_deps_missing()

        result = subprocess.run(
            [sys.executable, "-m", "pytest", *_LEAK_PAIR, "-q", "-p", "no:cacheprovider"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=900,
        )
        output = result.stdout + result.stderr

        if result.returncode != 0 and "ModuleNotFoundError" in output:
            pytest.skip(
                "optional SDKs missing in this environment; the leak-pair run "
                f"could not import its dependencies:\n{output[-2000:]}"
            )

        assert result.returncode == 0, (
            "the gateway isolation guard let one test file wipe the global tool "
            "registry for the next file in the same process (see "
            "_registry_pollution_keys in tests/gateway/conftest.py):\n"
            f"{output[-4000:]}"
        )
