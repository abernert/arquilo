# Copyright 2026 Alexander Bernert
# SPDX-License-Identifier: Apache-2.0
"""Freehand 0.1.2 headless transport. Each phase owns one fresh native session."""
from __future__ import annotations

from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Mapping

import safe_io
from agent_backend import resolve_effort, resolve_model, validate_options, validate_resources
from agent_process import AgentProcessError, _collect_process, observe_stop
from agent_types import CommandExec, RunResult, TransportResult, TransportTimeouts
from host_launcher import launcher_environment, resolve_executable, trusted_path
from native_transport import (NativeRequest, cancellation_reason, execution_result, finish_archive,
                              initialize_capture, start_process)
from process_tree import finish_cleanup
from runtime_failure import execution_error


SUPPORTED_VERSION = "0.1.2"
REQUIRED_FLAGS = ("--print", "--json", "--model", "--effort")
_OTHER_LAUNCHERS = {"claude", "codex"}


@dataclass(frozen=True, slots=True, kw_only=True)
class FreehandRequest(NativeRequest):
    label = "Freehand"
    review_snapshot: Path | None = None

    def __post_init__(self):
        NativeRequest.__post_init__(self)
        if self.review_snapshot is not None and (self.phase != "review" or self.sandbox != "read-only"):
            raise ValueError("An external review snapshot requires the read-only review phase")
        if self.output_schema and not self.decision_only:
            raise ValueError("Freehand has no native output-schema option")
        if self.output_schema:
            # Decide validates its response against the original request in the controller.
            if not isinstance(json.loads(safe_io.read_text(self.output_schema)), dict):
                raise ValueError("Freehand Decide expects a JSON schema object")


def build_command(request: FreehandRequest) -> list[str]:
    argv = [request.env.get("ARQUILO_FREEHAND_COMMAND", "freehand"), "-p", "-", "--json"]
    if request.model is not None:
        argv.extend(("--model", request.model))
    if request.reasoning_effort is not None:
        argv.extend(("--effort", request.reasoning_effort))
    return argv


def resolve_launcher(requested, *, cwd, env, workspace, additional_workspace=None) -> Path:
    if os.name == "nt":
        raise ValueError("Freehand requires a POSIX host. Run ARQUILO inside WSL2 on Windows.")
    if Path(requested).stem.lower() in _OTHER_LAUNCHERS:
        raise ValueError("Freehand cannot select a Codex or Claude launcher")
    roots = (workspace, cwd) if additional_workspace is None else (workspace, cwd, additional_workspace)
    environment = dict(env)
    for root in roots:
        environment = launcher_environment(environment, workspace=root)
    if "/" in requested:
        for root in roots:
            trusted_path(requested, workspace=root)
    path = resolve_executable(requested, workspace=workspace, env=environment)
    for root in roots:
        trusted_path(path, workspace=root)
    if path.stem.lower() in _OTHER_LAUNCHERS:
        raise ValueError("Freehand launcher resolved to a different backend")
    return path


def _host_environment(env, workspace, cwd):
    environment = launcher_environment(launcher_environment(env, workspace=workspace), workspace=cwd)
    # Freehand is a Python console script. In particular a workspace-relative
    # PYTHONPATH would import repository code before its CLI parses --version.
    for key in ("PYTHONPATH", "PYTHONHOME", "PYTHONINSPECT", "PYTHONSTARTUP"):
        environment.pop(key, None)
    environment["PYTHONSAFEPATH"] = "1"
    return environment


def probe_cli(*, cwd: Path, env: Mapping[str, str], timeout=10.0, require_schema=False,
              require_effort=False, launcher_workspace=None, resolved_launcher=None,
              require_boundary=True):
    """Probe only local metadata and the tool boundary. No provider request or login."""
    from freehand_boundary import check_boundary
    report = {"backend": "freehand", "status": "FAIL", "model_calls": 0, "version": None,
              "probes": [], "flags": {}}
    try:
        root = launcher_workspace or cwd
        environment = _host_environment(env, root, cwd)
        requested = env.get("ARQUILO_FREEHAND_COMMAND", "freehand")
        selected = resolved_launcher or resolve_launcher(requested, cwd=cwd, env=environment, workspace=root)
        metadata = {"requested": requested, "source": str(selected), "kind": "posix-executable",
                    "argv_prefix": [str(selected)]}
        report["launcher"] = metadata
        temp_root = Path(tempfile.gettempdir()).resolve()
        for workspace in (cwd, root):
            trusted_path(temp_root, workspace=workspace)
        with tempfile.TemporaryDirectory(prefix="arquilo-freehand-probe-", dir=temp_root) as host_cwd:
            for flag in ("--version", "--help"):
                process = start_process([str(selected), flag], host_cwd, environment, metadata)
                try:
                    output, err = process.communicate(timeout=timeout)
                finally:
                    cleanup = process.arquilo_process_tree.terminate(reason="metadata_probe_exit", grace_seconds=.1)
                    finish_cleanup(process.arquilo_process_tree.close, cleanup)
                report["probes"].append({"name": flag[2:], "exit_code": process.returncode, "stderr_present": bool(err)})
                if process.returncode != 0 or cleanup.errors:
                    raise ValueError(f"Freehand {flag} failed")
                value = output.decode("utf-8").strip()
                if flag == "--version":
                    match = re.fullmatch(r"freehand ([0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.-]{1,32})?)", value)
                    report["version"] = match.group(1) if match else None
                    if report["version"] != SUPPORTED_VERSION:
                        actual = report["version"] or "unrecognized banner"
                        raise ValueError(f"Expected freehand-ai=={SUPPORTED_VERSION}. Found {actual}.")
                else:
                    flags = set(re.findall(r"--[a-z][a-z-]*", value))
                    report["flags"] = {name: name in flags for name in REQUIRED_FLAGS}
                    if not all(report["flags"].values()):
                        raise ValueError("Freehand CLI does not support the required headless flags")
        if require_boundary:
            check_boundary(environment, cwd=cwd)
        report["status"] = "PASS"
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        report["detail"] = str(exc)
    return report


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key in Freehand event")
        result[key] = value
    return result


def _invalid_constant(value):
    raise ValueError(f"Invalid JSON constant in Freehand event: {value}")


class FreehandProtocol:
    def __init__(self, request, *, sessions_dir=None):
        self.request = request
        self.sessions_dir = sessions_dir
        self.session = None
        self.failed = False
        self.terminal = False
        self.command = None

    def accept(self, line, trace):
        if self.failed:
            return False
        try:
            event = json.loads(line, object_pairs_hook=_unique_pairs, parse_constant=_invalid_constant)
            if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                raise ValueError("Malformed Freehand event")
            return self._event(event, trace)
        except (ValueError, KeyError, TypeError):
            self.failed = True
            raise

    def _event(self, event, trace):
        kind = event["type"]
        if self.terminal:
            raise ValueError("Freehand emitted data after its terminal result")
        if kind == "result" and event.get("status") != "done":
            # 0.1.2 also exits zero on cost, turn or refusal limits.
            reason = event.get("summary")
            raise ValueError(f"Freehand run ended with status {event.get('status')!r}: {str(reason)[:512]}")
        if kind == "session":
            path, identifier = event.get("path"), event.get("id")
            if (self.session is not None or type(event.get("schema")) is not int or event["schema"] != 1
                    or event.get("version") != SUPPORTED_VERSION or event.get("resumed") is not False
                    or not isinstance(path, str) or not Path(path).is_absolute()
                    or not isinstance(identifier, str) or not re.fullmatch(r"[0-9]{8}-[0-9]{6}-[a-f0-9]{6}", identifier)
                    or identifier != Path(path).name
                    or self.sessions_dir is not None and Path(path).parent != self.sessions_dir):
                raise ValueError("Expected a fresh Freehand 0.1.2 schema-1 session")
            self.session = path
            trace.capture["verified_init"] = True
            trace.capture["session_id"] = identifier
            trace.capture["session_path"] = path
            return False
        if self.session is None:
            raise ValueError("Freehand event arrived before session metadata")
        if kind in {"tool_start", "tool_end"}:
            if self.request.decision_only or event.get("name") != "bash":
                raise ValueError("Freehand attempted a forbidden tool")
            if kind == "tool_start":
                args = event.get("args")
                if not isinstance(args, dict) or not isinstance(args.get("command"), str) or self.command is not None:
                    raise ValueError("Malformed Freehand Bash tool start")
                self.command = args["command"]
            else:
                if self.command is None or not isinstance(event.get("result"), str):
                    raise ValueError("Unexpected Freehand Bash tool end")
                trace.commands.append(CommandExec(command=self.command, status="completed", aggregated_output=event["result"]))
                self.command = None
        if kind == "result":
            if event.get("session") != self.session or self.command is not None:
                raise ValueError("Freehand terminal result has an inconsistent session or pending tool")
            answer = event.get("summary")
            if not isinstance(answer, str) or not answer.strip() or not isinstance(event.get("usage"), dict):
                raise ValueError("Malformed Freehand terminal result")
            trace.assistant_messages.append(answer)
            trace.capture["effective_model"] = event.get("model")
            trace.usage = event["usage"]
            trace.turn_completed = self.terminal = True
            return True
        # Schema 1 permits additive progress event types. None can supply an
        # answer, authorize a tool, or complete an invocation.
        return False


def execute(request: FreehandRequest) -> TransportResult:
    from freehand_boundary import freehand_environment
    request.__post_init__()
    if not request.decision_only:
        prompt = ("ARQUILO starts your Bash tool in the task workspace. Use workspace-relative paths "
                  "and run pwd in Bash to see the workspace directory.\n\n" + request.prompt)
        request = replace(request, prompt=prompt)
    command = build_command(request)
    trace = RunResult()
    try:
        payload = initialize_capture(
            request, trace, command, backend="freehand", session_id=None,
            answer_source="Freehand result.summary from a fresh session",
            policy="tool-free Decide" if request.decision_only else f"Docker Bash ({request.sandbox})")
        trace.capture.update(sandbox=request.sandbox, decision_only=request.decision_only,
                             tool_network=request.network_access and request.sandbox == "workspace-write",
                             review_snapshot=str(request.review_snapshot) if request.review_snapshot else None)
        reason = cancellation_reason(request)
        if reason:
            observe_stop(trace, reason)
        else:
            root = request.launcher_workspace or request.cwd
            env = _host_environment(request.env, root, request.cwd)
            selected = resolve_launcher(command[0], cwd=request.cwd, env=env, workspace=root)
            report = probe_cli(cwd=request.cwd, env=env, launcher_workspace=root,
                               resolved_launcher=selected, require_boundary=not request.decision_only)
            trace.capture["decision_cli_compatibility"] = report
            trace.capture["decision_cli_version"] = report["version"]
            if report["status"] != "PASS":
                raise ValueError(report["detail"])
            reason = cancellation_reason(request)
            if reason:
                observe_stop(trace, reason)
            else:
                with freehand_environment(env, cwd=request.cwd, sandbox=request.sandbox,
                                          network_access=request.network_access,
                                          decision_only=request.decision_only, launcher_workspace=root,
                                          review_snapshot=request.review_snapshot) as (environment, host_cwd):
                    argv = [str(selected), *command[1:]]
                    trace.capture["host_cwd"] = str(host_cwd)
                    home = environment.get("FREEHAND_HOME") or (Path(environment.get("HOME") or Path.home()) / ".freehand")
                    protocol = FreehandProtocol(request, sessions_dir=Path(home) / "sessions")
                    with safe_io.open_file(request.pretty_log, "a", encoding="utf-8") as log:
                        log.write(f"[freehand] phase={request.phase} capture={trace.capture_dir}\n")
                    process = start_process(argv, host_cwd, environment, report["launcher"])
                    try:
                        _collect_process(request, trace, payload, process, protocol=protocol)
                    finally:
                        cleanup = process.arquilo_process_tree.terminate(
                            reason="transport_scope_exit", grace_seconds=request.timeouts.kill_grace)
                        finish_cleanup(process.arquilo_process_tree.close, cleanup)
                        trace.process_exit_code = cleanup.parent_exit_after
                        trace.capture["process_tree"] = cleanup.metadata()
                        if cleanup.interrupted:
                            observe_stop(trace, "KeyboardInterrupt")
                        if cleanup.errors:
                            raise RuntimeError("; ".join(cleanup.errors))
                if not trace.process_stop_triggered and not trace.execution_error and request.output_last_message:
                    safe_io.write_bytes(request.output_last_message, trace.end_answer.encode("utf-8"), exclusive=True)
    except AgentProcessError as exc:
        trace = exc.result
    except KeyboardInterrupt:
        observe_stop(trace, "KeyboardInterrupt")
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        trace.execution_error = execution_error(f"Freehand execution failed: {exc}",
                                                code="freehand_execution_failed", phase=request.phase)
    finally:
        if trace.capture:
            finish_archive(request, trace, backend="Freehand")
    return TransportResult(execution_result(trace, request.phase), trace)


def run_freehand_exec_json(prompt, cwd, *, sandbox, output_last_message_path, raw_log, pretty_log,
                           extra_args=(), model=None, reasoning_effort=None, network_access=False,
                           output_schema_path=None, env=None, timeouts=None, config_profile=None,
                           mcp_servers=None, **kwargs):
    validate_options("freehand", config_profile=config_profile, extra_args=extra_args)
    validate_resources("freehand", mcp=mcp_servers)
    environment = dict(os.environ if env is None else env)
    request = FreehandRequest(
        prompt=prompt, cwd=cwd, sandbox=sandbox, env=environment, raw_log=raw_log, pretty_log=pretty_log,
        model=resolve_model(model, backend="freehand", environ=environment),
        reasoning_effort=resolve_effort(reasoning_effort, backend="freehand", environ=environment),
        network_access=network_access, output_schema=output_schema_path, output_last_message=output_last_message_path,
        timeouts=timeouts or TransportTimeouts(), **kwargs)
    return execute(request).trace
