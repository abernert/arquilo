# Copyright 2026 Alexander Bernert
# SPDX-License-Identifier: Apache-2.0
"""Real subprocess tests of the Freehand adapter, with synthetic CLI and Docker peers."""
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent_types import TransportTimeouts
from decision_exec import DecisionExecSettings, execute_decision
from decision_request import DecisionRequest
from freehand_transport import FreehandRequest, execute

DOCKER_FIXTURE = """
import sys
if sys.argv[1:3] == ["image", "inspect"]:
    print("sha256:" + "a" * 64)
elif sys.argv[1:2] == ["create"]:
    print("c" * 64)
elif sys.argv[1:2] not in (["start"], ["rm"]):
    raise SystemExit("Unexpected Docker args: " + repr(sys.argv[1:]))
"""

OTHER_BACKEND_FIXTURE = """
from pathlib import Path
Path(__file__).with_name("other-backend-started").touch()
raise SystemExit(99)
"""


@unittest.skipIf(os.name == "nt", "Freehand uses POSIX executables; Windows users run under WSL2")
class FreehandBackendTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.work = self.base / "workspace with spaces"
        self.host = self.base / "bin"
        self.logs = self.base / "logs"
        self.home = self.base / "home"
        for directory in (self.work, self.host, self.logs, self.home):
            directory.mkdir()
        sources = {
            "freehand": (ROOT / "tests" / "fixtures" / "freehand_cli_fixture.py").read_text(),
            "docker": DOCKER_FIXTURE,
            "codex": OTHER_BACKEND_FIXTURE,
            "claude": OTHER_BACKEND_FIXTURE,
        }
        for name, body in sources.items():
            path = self.host / name
            path.write_text(f"#!{sys.executable}\n" + body, encoding="utf-8")
            path.chmod(0o700)
        self.env = {
            "PATH": os.pathsep.join((str(self.host), os.defpath)),
            "HOME": str(self.home),
            "TMPDIR": str(self.base),
            "FREEHAND_HOME": str(self.home / ".freehand"),
            "ARQUILO_FREEHAND_COMMAND": str(self.host / "freehand"),
            "ARQUILO_FREEHAND_MODEL": "test/freehand",
            "ARQUILO_FREEHAND_REASONING_EFFORT": "high",
            "ARQUILO_CLAUDE_CODE_MODEL": "wrong-claude-model",
            "ARQUILO_CODEX_MODEL": "wrong-codex-model",
            "ARQUILO_DECISION_MODEL": "wrong-codex-decision-model",
            "ARQUILO_CLAUDE_CODE_COMMAND": str(self.host / "claude"),
            "PYTHONUTF8": "1",
        }
        self.mode("success")

    def mode(self, name):
        (self.host / "fixture-mode").write_text(name, encoding="utf-8")

    def rows(self):
        self.assertFalse((self.host / "other-backend-started").exists())
        return [json.loads(row) for row in (self.host / "calls.jsonl").read_text().splitlines()]

    def request(self, prompt):
        return FreehandRequest(prompt=prompt, cwd=self.work, env=self.env, raw_log=self.logs / "raw.jsonl",
            pretty_log=self.logs / "pretty.log", output_last_message=self.logs / "answer.txt",
            sandbox="read-only", decision_only=True,
            timeouts=TransportTimeouts(total=12, stall=6, kill_grace=.1, post_turn_grace=2))

    def test_exact_input_and_correlated_terminal_answer_are_archived(self):
        prompt = 'Prüfe den Text "$(unexpanded)"\nauf Zeilenumbrüche.\n'
        request = self.request(prompt)
        result = execute(request)
        self.assertTrue(result.execution.succeeded, str(result.execution.failure))
        row, = self.rows()
        self.assertEqual(row["prompt"], prompt)
        self.assertEqual(row["argv"][row["argv"].index("-p") + 1], "-")
        self.assertIn("--json", row["argv"])
        self.assertNotIn(prompt, row["argv"])
        self.assertEqual(request.output_last_message.read_text(), "The fixture completed the requested task.")
        directory = result.trace.capture_dir
        self.assertEqual((directory / "prompt.utf8").read_bytes(), prompt.encode())
        self.assertIn(b"Partial stream content", (directory / "stdout.bin").read_bytes())
        capture = json.loads((directory / "capture.json").read_text())
        self.assertEqual(capture["backend"], "freehand")
        for stream in ("stdin", "stdout", "stderr"):
            self.assertTrue(capture[stream]["complete"])

    def test_unusable_results_never_publish_the_final_answer(self):
        modes = ("stopped_max_turns", "stopped_max_cost", "stopped_refusal", "blank-answer",
                 "missing-result", "malformed", "foreign-session", "nonzero", "unexpected-tool")
        for mode in modes:
            with self.subTest(mode=mode):
                self.mode(mode)
                request = self.request("Check this response.")
                result = execute(request)
                self.assertFalse(result.execution.succeeded)
                self.assertFalse(request.output_last_message.exists())
        self.assertEqual(len(self.rows()), len(modes))

    def test_unqualified_cli_version_stops_before_model_call(self):
        launcher = self.host / "freehand"
        launcher.write_text(launcher.read_text().replace("freehand 0.1.2", "freehand 0.1.3"))
        result = execute(self.request("Check this response."))
        self.assertFalse(result.execution.succeeded)
        self.assertEqual(result.trace.capture["decision_cli_version"], "0.1.3")
        self.assertFalse((self.host / "calls.jsonl").exists())

    def test_stop_before_launch_preserves_controller_cancellation(self):
        stop = self.work / "process_stop"
        stop.write_text("Stopped by operator", encoding="utf-8")
        request = replace(self.request("Check this response."), process_stop_path=stop)
        result = execute(request)
        self.assertTrue(result.trace.process_stop_triggered)
        self.assertFalse(request.output_last_message.exists())
        self.assertFalse((self.host / "calls.jsonl").exists())

    def test_decide_validates_the_option_inside_a_successful_summary(self):
        self.mode("wrong-option")
        request = DecisionRequest(question="Has the task completed?", options=("COMPLETE", "INCOMPLETE"),
                                  context=(), run_id="run", task_id="one", phase="decide", attempt_id="1")
        settings = DecisionExecSettings(backend="freehand", project_root=self.work, env=self.env,
                                        log_root=self.logs, temp_root=self.base)
        call = execute_decision(request, settings=settings)
        self.assertFalse(call.result.valid)
        self.assertEqual(call.result.failure.code, "decision_invalid_response")
        row, = self.rows()
        self.assertEqual(row["phase"], "decision")
        self.assertNotEqual(row["cwd"], str(self.work))

    def test_doctor_metadata_and_explicit_functional_probe(self):
        args = [sys.executable, "-B", str(ROOT / "arquilo_doctor.py"), "--backend", "freehand",
                "--workdir", str(self.work), "--json"]
        for check_decide in (False, True):
            with self.subTest(check_decide=check_decide):
                result = subprocess.run(args + (["--check-decide"] if check_decide else []),
                    env=self.env, cwd=self.work, text=True, capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                report = json.loads(result.stdout)
                self.assertEqual(report["backend"], "freehand")
                self.assertEqual(report["checks_status"], "PASS")
                self.assertEqual(report["model_calls"], int(check_decide))
                if check_decide:
                    self.assertEqual(report["decision_probe"]["status"], "PASS")
                    row, = self.rows()
                    self.assertEqual(row["phase"], "decision")
                else:
                    self.assertFalse((self.host / "calls.jsonl").exists())

    def test_workspace_request_fails_before_model_when_image_is_unavailable(self):
        docker = self.host / "docker"
        docker.write_text(f"#!{sys.executable}\nraise SystemExit(1)\n", encoding="utf-8")
        request = FreehandRequest(prompt="Edit the project.", cwd=self.work, env=self.env,
            raw_log=self.logs / "raw.jsonl", pretty_log=self.logs / "pretty.log")
        result = execute(request)
        self.assertFalse(result.execution.succeeded)
        self.assertFalse((self.host / "calls.jsonl").exists())
        self.assertFalse((self.host / "other-backend-started").exists())

    def run_tasklist(self):
        todo = self.work / "tasks.md"
        todo.write_text("1. ***TASK***: Read the task and return a short acknowledgement.\n",
                        encoding="utf-8")
        state = self.base / "state"
        result = subprocess.run([sys.executable, "-B", str(ROOT / "arquilo.py"), "tasklist", "run",
            "--backend", "freehand", "--workdir", str(self.work), "--todo-file", str(todo),
            "--state-dir", str(state), "--prompt-config", "en", "--process-stop-policy", "controller-only",
            "--max-calls", "4"], cwd=self.work, env=self.env, capture_output=True, text=True, timeout=30)
        return todo, result

    def test_failed_mandatory_review_keeps_the_task_open(self):
        self.mode("review-stops")
        todo, result = self.run_tasklist()
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("***DONE***", todo.read_text())
        self.assertEqual([row["phase"] for row in self.rows()], ["production", "review"])

    def test_tasklist_routes_execution_review_and_decide_to_freehand(self):
        todo, result = self.run_tasklist()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("***DONE***", todo.read_text())
        rows = self.rows()
        self.assertEqual([row["phase"] for row in rows], ["production", "review", "decision"])
        self.assertEqual(len({row["session"] for row in rows}), 3)
        for row in rows:
            self.assertFalse(Path(row["cwd"]).is_relative_to(self.work))
            argv = row["argv"]
            self.assertEqual(argv[argv.index("--model") + 1], "test/freehand")
            self.assertEqual(argv[argv.index("--effort") + 1], "high")
            self.assertNotIn("--resume", argv)


if __name__ == "__main__":
    unittest.main()
