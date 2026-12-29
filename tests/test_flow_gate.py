"""Synthetic Skill events test hook capability, not native dispatch."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class FlowGate(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)

    def send(self, code=0, **fields):
        event = dict(session_id="one", cwd="/project", hook_event_name="PreToolUse",
                     tool_name="Skill", tool_input={"skill": "flow-03-dev"})
        if "prompt" in fields:
            event["hook_event_name"] = "UserPromptSubmit"
        event.update(fields)
        result = subprocess.run(
            [sys.executable, ".codex-isolated/hooks/flow-gate.py"],
            input=json.dumps(event), text=True, capture_output=True,
            env=dict(os.environ, CODEX_HOME=str(self.home)))
        self.assertEqual(result.returncode, code, result.stderr)
        if code:
            self.assertIn("flow-02-review", result.stderr)

    def test_question_does_not_select_stage(self):
        self.send(prompt="$flow-02-review — это пример, что делает команда?")
        self.send()

    def test_scope_change_via_other_skill(self):
        self.send(prompt="$flow-02-review")
        self.send(cwd="/other", tool_input={"skill": "other"})
        self.send()

    def test_single_word_topic(self):
        self.send(prompt="$flow-02-review billing", topic="billing")
        self.send(2, topic="billing")
        self.send(prompt="$flow-02-review example", topic="billing")
        self.send(topic="billing")

    def test_request(self):
        self.send(prompt="$flow-02-review private-text")
        for path in self.home.rglob("*"):
            if path.is_file():
                self.assertNotIn("private-text", path.read_text())
                self.assertEqual(path.stat().st_mode & 0o077, 0)
        self.send(tool_input={"skill": "flow-02-review"})
        self.send(tool_name="Read")
        self.send(session_id="two")
        self.send(2)
        self.send(cwd="/elsewhere")
        self.send()

    def test_topic(self):
        self.send(prompt="$flow-02-review", topic="alpha")
        self.send(2, topic="alpha")
        self.send(topic="beta")
        self.send(topic="alpha")

    def test_replacement(self):
        for prompt in ('"$flow-02-review"', "example $flow-02-review", "ok", "$flow-02-review-extra", "$flow-07-done"):
            self.send(prompt="$flow-02-review")
            self.send(prompt=prompt)
            self.send()

    def test_five_stage_prod_and_audit(self):
        self.send(prompt="$flow-04-prod")
        self.send(tool_input={"skill": "flow-04-prod"})
        result = subprocess.run(
            [sys.executable, ".codex-isolated/hooks/flow-gate.py"],
            input=json.dumps(dict(session_id="one", cwd="/project", hook_event_name="PreToolUse",
                                  tool_name="Skill", tool_input={"skill": "flow-05-audit"})),
            text=True, capture_output=True,
            env=dict(os.environ, CODEX_HOME=str(self.home)))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("flow-04-prod", result.stderr)

    def test_stage_00_research_gate(self):
        self.send(prompt="$flow-00-research")
        self.send(tool_input={"skill": "flow-00-research"})
        for other in ("flow-01-task", "flow-02-review", "flow-03-dev", "flow-04-prod", "flow-05-audit"):
            result = subprocess.run(
                [sys.executable, ".codex-isolated/hooks/flow-gate.py"],
                input=json.dumps(dict(session_id="one", cwd="/project", hook_event_name="PreToolUse",
                                      tool_name="Skill", tool_input={"skill": other})),
                text=True, capture_output=True,
                env=dict(os.environ, CODEX_HOME=str(self.home)))
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("flow-00-research", result.stderr)

    def test_stage_00_and_01_with_auto_flag(self):
        self.send(prompt="$flow-00-research --auto billing-fix")
        self.send(tool_input={"skill": "flow-00-research"})
        result = subprocess.run(
            [sys.executable, ".codex-isolated/hooks/flow-gate.py"],
            input=json.dumps(dict(session_id="one", cwd="/project", hook_event_name="PreToolUse",
                                  tool_name="Skill", tool_input={"skill": "flow-02-review"})),
            text=True, capture_output=True,
            env=dict(os.environ, CODEX_HOME=str(self.home)))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("flow-00-research", result.stderr)


if __name__ == "__main__":
    unittest.main()
