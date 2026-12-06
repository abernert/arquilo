# Copyright 2026 Alexander Bernert
# SPDX-License-Identifier: Apache-2.0
"""Shared request validation, subprocess ownership and evidence for native JSONL backends."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
from types import MappingProxyType
from typing import Callable, ClassVar, Mapping

import safe_io
from agent_process import read_stop_signal
from agent_types import TransportTimeouts
from process_tree import ProcessTree
from project_logs import numbered_directory
from runtime_contracts import ExecutionResult, ExecutionStatus, Failure, FailureKind
from runtime_failure import execution_error
from runtime_files import atomic_write_text, native_path


@dataclass(frozen=True, slots=True, kw_only=True)
class NativeRequest:
    label: ClassVar[str] = "Agent"
    prompt: str
    cwd: Path
    env: Mapping[str, str]
    raw_log: Path
    pretty_log: Path
    phase: str = "execution"
    sandbox: str = "workspace-write"
    network_access: bool = False
    decision_only: bool = False
    output_schema: Path | None = None
    output_last_message: Path | None = None
    model: str | None = None
    reasoning_effort: str | None = None
    timeouts: TransportTimeouts = field(default_factory=TransportTimeouts)
    process_stop_path: Path | None = None
    launcher_workspace: Path | None = None
    cancel_requested: Callable[[], str | None] | None = None
    verbose: bool = False
    console_todo_id: str | None = None
    log_redactor: Callable[[str], str] | None = None

    def __post_init__(self):
        if not isinstance(self.prompt, str) or not self.prompt.strip():
            raise ValueError(f"{self.label} prompt must be non-empty")
        if self.sandbox not in {"workspace-write", "read-only"}:
            raise ValueError(f"{self.label} backend supports workspace-write or read-only only")
        for key in ("network_access", "decision_only", "verbose"):
            if type(getattr(self, key)) is not bool:
                raise ValueError(f"{key} must be bool")
        if self.decision_only and (self.sandbox != "read-only" or self.network_access):
            raise ValueError("Decide requires read-only and no tool network")
        if not isinstance(self.timeouts, TransportTimeouts):
            raise ValueError("Invalid transport timeouts")
        env = dict(self.env)
        if any(not isinstance(k, str) or not isinstance(v, str) or not k or "=" in k or "\0" in k + v
               for k, v in env.items()):
            raise ValueError("Invalid trusted process environment")
        if os.name == "nt":
            seen = {}
            for k, v in env.items():
                if k.upper() in seen and seen[k.upper()] != v:
                    raise ValueError("Conflicting Windows environment aliases")
                seen[k.upper()] = v
        object.__setattr__(self, "env", MappingProxyType(env))
        cwd = native_path(self.cwd, label=f"{self.label} cwd")
        object.__setattr__(self, "cwd", cwd)
        if self.launcher_workspace is not None:
            root = Path(self.launcher_workspace)
            if not root.is_absolute():
                raise ValueError(f"{self.label} launcher workspace must be absolute")
            object.__setattr__(self, "launcher_workspace", native_path(root, label=f"{self.label} launcher workspace"))
        outputs = []
        for name in ("raw_log", "pretty_log", "output_schema", "output_last_message", "process_stop_path"):
            value = getattr(self, name)
            if value is not None:
                path = (safe_io.lexical_path(cwd / Path(value)) if name == "process_stop_path"
                        else safe_io.check_path(cwd / Path(value)))
                object.__setattr__(self, name, path)
                if name != "process_stop_path":
                    outputs.append(path)
        if len(outputs) != len(set(outputs)):
            raise ValueError(f"{self.label} output paths must be distinct")
        if self.output_last_message is not None and self.output_last_message.exists():
            raise ValueError(f"{self.label} response path must initially be absent")


def start_process(argv, cwd, environment, metadata):
    tree, proc = ProcessTree(), None
    try:
        proc = subprocess.Popen(argv, cwd=str(cwd), env=environment, shell=False,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=False, bufsize=0, **tree.popen_options)
        proc.arquilo_process_tree, proc.arquilo_launcher, proc.arquilo_argv = tree, metadata, argv
        tree.bind(proc)
        return proc
    except BaseException:
        tree.abort_start(proc)
        raise


def initialize_capture(request, trace, command, *, backend, session_id, answer_source, policy):
    payload = request.prompt.encode("utf-8")
    phase_dir = "production" if request.phase == "auftrag" else request.phase
    trace.capture_dir = numbered_directory(request.raw_log.parent, phase_dir)
    trace.capture = {
        "schema_version": f"arquilo.{backend.replace('-', '_')}.io_capture.v1",
        "backend": backend,
        "phase": request.phase,
        "cwd": str(request.cwd),
        "argv": command,
        "session_id": session_id,
        "started_at": datetime.now().astimezone().isoformat(),
        "diagnostics": [],
        "stdin": {"expected_bytes": len(payload), "archived_bytes": len(payload),
                  "written_bytes": 0, "closed": False},
        "raw_files": {"stdin": "prompt.utf8", "stdout": "stdout.bin", "stderr": "stderr.bin"},
        "answer_file": "response.txt",
        "answer_source": answer_source,
        "cli_answer_file": str(request.output_last_message) if request.output_last_message else None,
        "policy": policy,
    }
    for stream in ("stdout", "stderr"):
        trace.capture[stream] = {"received_bytes": 0, "archived_bytes": 0, "eof": False, "invalid_utf8_bytes": 0}
    safe_io.write_bytes(trace.capture_dir / "prompt.utf8", payload, exclusive=True)
    for name in ("stdout.bin", "stderr.bin", "response.txt"):
        safe_io.write_bytes(trace.capture_dir / name, b"", exclusive=True)
    for log in (request.raw_log, request.pretty_log):
        with safe_io.open_file(log, "a", encoding="utf-8"):
            pass
    return payload


def cancellation_reason(request):
    return read_stop_signal(request.process_stop_path) or (
        request.cancel_requested() if request.cancel_requested else None)


def finish_archive(request, trace, *, backend):
    try:
        atomic_write_text(trace.capture_dir / "response.txt", trace.end_answer)
        for name in ("stdout", "stderr"):
            stats = trace.capture[name]
            stats["complete"] = stats["eof"] and stats["received_bytes"] == stats["archived_bytes"]
        stdin = trace.capture["stdin"]
        stdin["complete"] = (stdin["closed"]
                            and stdin["expected_bytes"] == stdin["written_bytes"] == stdin["archived_bytes"])
        trace.capture.update(
            finished_at=datetime.now().astimezone().isoformat(),
            process_exit_code=trace.process_exit_code,
            completion_seen=trace.turn_completed,
            process_stop_triggered=trace.process_stop_triggered,
            cancellation_reason=trace.process_stop_details,
            error=trace.execution_error,
            stream_errors=trace.stream_errors,
            status="failed" if trace.execution_error else "cancelled" if trace.process_stop_triggered else "succeeded",
        )
        atomic_write_text(trace.capture_dir / "capture.json", json.dumps(trace.capture, ensure_ascii=True, indent=2) + "\n")
    except (OSError, ValueError) as exc:
        trace.stream_errors.append({"type": "log_error", "message": str(exc)})
        trace.execution_error = execution_error(
            f"{backend} archive incomplete: {exc}", code=f"{backend.lower()}_archive_failed", phase=request.phase)


def execution_result(trace, phase):
    fields = dict(answer=trace.end_answer, process_exit_code=trace.process_exit_code, completion_seen=trace.turn_completed)
    if trace.execution_error:
        error = trace.execution_error
        failure = Failure(kind=FailureKind.EXECUTION, code=error["code"], message=error["message"], phase=phase)
        return ExecutionResult(status=ExecutionStatus.FAILED, failure=failure, **fields)
    if trace.process_stop_triggered:
        return ExecutionResult(status=ExecutionStatus.CANCELLED, cancellation_reason=trace.process_stop_details, **fields)
    return ExecutionResult(status=ExecutionStatus.SUCCEEDED, **fields)
