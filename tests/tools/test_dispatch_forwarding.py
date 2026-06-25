#!/usr/bin/env python3
"""Guard: the LIVE dispatch path (AIAgent._dispatch_delegate_task) must forward
top-level model + agent_type to delegate_task. They were silently dropped before
(the registry handler that forwarded them is dead code on the live path, which is
agent/tool_executor.py -> _dispatch_delegate_task). This test is the regression
guard that was missing.

Run: .venv/bin/python -m pytest tests/tools/test_dispatch_forwarding.py -q
"""
import unittest
from unittest.mock import MagicMock, patch


class TestDispatchForwarding(unittest.TestCase):
    def test_dispatch_forwards_model_and_agent_type(self):
        from run_agent import AIAgent

        captured = {}

        def fake_delegate(**kwargs):
            captured.update(kwargs)
            return "{}"

        with patch("tools.delegate_tool.delegate_task", side_effect=fake_delegate):
            AIAgent._dispatch_delegate_task(
                # _delegate_depth must be a real int: the live path now derives
                # background=(not _is_subagent) from `getattr(self, "_delegate_depth", 0) > 0`.
                MagicMock(_delegate_depth=0),
                {"goal": "g", "model": "some/model", "agent_type": "coder"},
            )
        self.assertEqual(captured.get("model"), "some/model")
        self.assertEqual(captured.get("agent_type"), "coder")
        self.assertEqual(captured.get("goal"), "g")

    def test_omitted_fields_pass_none(self):
        """No top-level model/agent_type -> None, byte-for-byte the prior behaviour."""
        from run_agent import AIAgent

        captured = {}

        def fake_delegate(**kwargs):
            captured.update(kwargs)
            return "{}"

        with patch("tools.delegate_tool.delegate_task", side_effect=fake_delegate):
            AIAgent._dispatch_delegate_task(MagicMock(_delegate_depth=0), {"goal": "g"})
        self.assertIsNone(captured.get("model"))
        self.assertIsNone(captured.get("agent_type"))


if __name__ == "__main__":
    unittest.main()
