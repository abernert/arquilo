# Copyright 2026 Alexander Bernert
# SPDX-License-Identifier: Apache-2.0
"""Loopback Chat Completions provider for testing the genuine Freehand CLI."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading


@contextmanager
def local_provider(tool_command):
    """Request one Bash tool call and return its exact tool output in the next reply."""
    observations = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path != "/v1/chat/completions":
                self.send_error(404)
                return
            data = self.rfile.read(int(self.headers["Content-Length"]))
            request = json.loads(data)
            observations.append(request)
            messages = request["messages"]
            result = next((msg for msg in reversed(messages) if msg["role"] == "tool"), None)
            if result is None:
                message = {
                    "role": "assistant", "content": None,
                    "tool_calls": [{
                        "id": "test-command", "type": "function",
                        "function": {"name": "bash", "arguments": json.dumps({"command": tool_command})},
                    }],
                }
                finish_reason = "tool_calls"
            else:
                message = {"role": "assistant", "content": result["content"]}
                finish_reason = "stop"
            response = {
                "id": "local-test", "object": "chat.completion", "created": 0, "model": request["model"],
                "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 9, "total_tokens": 21},
            }
            body = json.dumps(response).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1", observations
        finally:
            server.shutdown()
            thread.join()
