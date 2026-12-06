# Copyright 2026 Alexander Bernert
# SPDX-License-Identifier: Apache-2.0
"""Freehand 0.1.2 + Docker integration. Set ARQUILO_TEST_FREEHAND_DOCKER=1 to run."""
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent_types import TransportTimeouts
from freehand_transport import FreehandRequest, execute
import git_snapshot


@unittest.skipUnless(os.environ.get("ARQUILO_TEST_FREEHAND_DOCKER") == "1",
                     "opt in with an installed Freehand 0.1.2 and a running Docker daemon")
class FreehandDockerIntegration(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.work = self.base / "workspace with spaces"
        self.home = self.base / "freehand home"
        self.logs = self.base / "logs"
        for directory in (self.work, self.home, self.logs):
            directory.mkdir()

    def run_tool(self, command, *, phase, sandbox, prompt, snapshot=None, network_access=False):
        from fixtures.freehand_local_provider import local_provider

        with local_provider(command) as (api_base, observations):
            config = {"provider": "openai-chat", "api_base": api_base, "auth": "none",
                      "model": "offline-test", "session_titles": "off", "model_catalog_url": None,
                      "request_max_retries": 0, "stream_max_retries": 0, "unbounded_connection_retries": False}
            (self.home / "config.json").write_text(json.dumps(config), encoding="utf-8")
            env = dict(os.environ, FREEHAND_HOME=str(self.home), NO_PROXY="localhost,127.0.0.1")
            request = FreehandRequest(prompt=prompt, cwd=self.work, env=env, phase=phase,
                sandbox=sandbox, network_access=network_access, review_snapshot=snapshot,
                raw_log=self.logs / f"{phase}.jsonl", pretty_log=self.logs / f"{phase}.log",
                timeouts=TransportTimeouts(total=60, stall=30, kill_grace=1, post_turn_grace=5))
            result = execute(request)
        stderr_path = result.trace.capture_dir / "stderr.bin"
        stderr = stderr_path.read_text(errors="replace") if stderr_path.is_file() else ""
        self.assertTrue(result.execution.succeeded, f"{result.execution.failure}\n{stderr}")
        self.assertEqual(len(result.trace.commands), 1)
        self.assertEqual(result.trace.commands[0].command, command)
        self.assertTrue(any(message.get("role") == "tool" for call in observations
                            for message in call["messages"]))
        return result.execution.answer

    def test_workspace_write_and_frozen_read_only_review_with_network_isolation(self):
        # The real shell executes in the mounted workspace and has only loopback.
        command = shlex.join(["python", "-c",
            "from pathlib import Path; import socket; "
            "assert {name for _, name in socket.if_nameindex()} == {'lo'}; "
            "Path('proof.txt').write_text('frozen candidate'); print('PRODUCTION_OK')"])
        answer = self.run_tool(command, phase="auftrag", sandbox="workspace-write", prompt="Create the proof.")
        self.assertIn("PRODUCTION_OK", answer)
        self.assertEqual((self.work / "proof.txt").read_text(), "frozen candidate")

        # Use the same selected-output snapshot builder as the publication reviewer.
        request = git_snapshot.new_request(self.base / "state", self.work, ["proof.txt"],
            run="docker", task="one", attempt="first", parent="f" * 40, modes={})
        token, _ = git_snapshot.capture(request, self.work, 1)
        candidate = Path(request["directory"]) / token["candidate"] / "workspace"
        prompt = git_snapshot.review_instructions(request, token)
        (self.work / "proof.txt").write_text("live revision", encoding="utf-8")
        check = """from pathlib import Path
import errno
import socket
import sys
snapshot = Path(sys.argv[1])
assert Path('proof.txt').read_text() == 'live revision'
assert (snapshot / 'proof.txt').read_text() == 'frozen candidate'
assert {name for _, name in socket.if_nameindex()} == {'lo'}
for path in (Path.cwd(), snapshot):
    try:
        (path / 'new-file').write_text('must be blocked')
    except OSError as err:
        assert err.errno == errno.EROFS, err
    else:
        raise AssertionError(f'write succeeded in {path}')
print('REVIEW_OK')
"""
        answer = self.run_tool(shlex.join(["python", "-c", check, str(candidate)]), phase="review",
            sandbox="read-only", prompt=prompt, snapshot=candidate, network_access=True)
        self.assertIn("REVIEW_OK", answer)
        self.assertFalse((candidate / "new-file").exists())
        self.assertFalse((self.work / "new-file").exists())


if __name__ == "__main__":
    unittest.main()
