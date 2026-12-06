# Copyright 2026 Alexander Bernert
# SPDX-License-Identifier: Apache-2.0
"""Native Claude Code print/stream-json adapter. Never launches or probes Codex.

Fresh sessions, trusted user authentication/provider settings, no model default,
no CLI retry/fallback, strict terminal/session/protocol checks, retained raw I/O.
Native tool permissions are not a whole-process OS isolation guarantee.
"""
from __future__ import annotations
from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import re
import subprocess
from typing import Mapping
from uuid import uuid4

import safe_io
from agent_types import RunResult, TransportResult, TransportTimeouts, FileChange, CommandExec
from agent_process import _collect_process, AgentProcessError, observe_stop
from claude_launcher import resolve_launcher
from host_launcher import launcher_environment
from process_tree import finish_cleanup
from runtime_failure import execution_error
from native_transport import (NativeRequest, cancellation_reason, execution_result,
                              finish_archive, initialize_capture, start_process)
from agent_backend import resolve_model, resolve_effort, validate_options, validate_resources

REQUIRED_FLAGS = ("--print", "--output-format", "--verbose", "--session-id", "--no-session-persistence",
                  "--permission-mode", "--tools", "--allowedTools", "--disallowedTools",
                  "--strict-mcp-config", "--mcp-config", "--setting-sources", "--settings",
                  "--disable-slash-commands", "--safe-mode")
READ_TOOLS = ("Read", "Glob", "Grep")
WRITE_TOOLS = (*READ_TOOLS, "Edit", "Write", "Bash")


def _strict_json(text):
    def pairs(values):
        result = {}
        for key, value in values:
            if key in result:
                raise ValueError("Duplicate JSON key in native Claude event")
            result[key] = value
        return result
    def constant(value):
        raise ValueError("Non-finite JSON value in native Claude event")
    return json.loads(text, object_pairs_hook=pairs, parse_constant=constant)


@dataclass(frozen=True, slots=True, kw_only=True)
class ClaudeRequest(NativeRequest):
    label = "Claude"
    session_id: str = field(default_factory=lambda: str(uuid4()))

    def __post_init__(self):
        NativeRequest.__post_init__(self)
        from uuid import UUID
        if str(UUID(self.session_id)) != self.session_id:
            raise ValueError("Claude session must be a canonical UUID")


def selected_tools(request):
    return () if request.decision_only else READ_TOOLS if request.sandbox == "read-only" else WRITE_TOOLS


def policy_settings(request):
    # User/provider configuration stays native; repository settings/extensions
    # cannot select additional task tools or installed hooks. Bundled runtime
    # components still execute as part of the trusted native CLI.
    settings = {"disableAllHooks": True, "autoMemoryEnabled": False,
                "permissions": {"defaultMode": "dontAsk"}}
    if request.sandbox != "read-only":
        settings["sandbox"] = {"enabled": True, "failIfUnavailable": True,
            "allowUnsandboxedCommands": False, "autoAllowBashIfSandboxed": True,
            "filesystem": {"disabled": False},
            "network": {"deniedDomains": [] if request.network_access else ["*"],
                        "allowLocalBinding": False}}
    return settings


def build_command(request: ClaudeRequest) -> list[str]:
    tools = selected_tools(request)
    auto_allow = [name for name in tools if name not in {"Edit", "Write"}]
    auto_allow += [name + "(./**)" for name in tools if name in {"Edit", "Write"}]
    command = [request.env.get("ARQUILO_CLAUDE_CODE_COMMAND", "claude"), "--print",
        "--output-format", "stream-json", "--verbose", "--session-id", request.session_id,
        "--no-session-persistence", "--permission-mode", "dontAsk", "--tools", ",".join(tools),
        "--allowedTools", ",".join(auto_allow), "--disallowedTools", "mcp__*,Agent,Task,Skill,WebFetch,WebSearch",
        "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
        "--setting-sources", "user", "--disable-slash-commands", "--safe-mode",
        "--settings", json.dumps(policy_settings(request), separators=(",", ":"))]
    if request.model is not None:
        command += ["--model", request.model]
    if request.reasoning_effort is not None:
        command += ["--effort", request.reasoning_effort]
    if request.output_schema is not None:
        schema = _strict_json(safe_io.read_text(request.output_schema))
        if not isinstance(schema, dict):
            raise ValueError("Output schema must be a JSON object")
        command += ["--json-schema", json.dumps(schema, separators=(",", ":"))]
    return command


def _start(command, cwd, env, *, launcher_workspace=None, resolved_launcher=None):
    root = launcher_workspace if launcher_workspace is not None else cwd
    environment = launcher_environment(launcher_environment(env, workspace=root), workspace=cwd)
    launcher = resolved_launcher or resolve_launcher(command[0], cwd=cwd, env=environment,
        workspace=root, additional_workspace=cwd)
    environment = launcher_environment(launcher_environment(environment, workspace=root,
        executable=launcher.argv[0]), workspace=cwd, executable=launcher.argv[0])
    argv = [*launcher.argv, *command[1:]]
    return start_process(argv, cwd, environment, launcher.metadata())


def probe_cli(*, cwd: Path, env: Mapping[str,str], timeout=10.0, require_schema=False,
              require_effort=False, launcher_workspace=None, resolved_launcher=None):
    report = {"status":"FAIL", "backend":"claude-code", "version":None, "probes":[], "flags":{}, "model_calls":0}
    name = env.get("ARQUILO_CLAUDE_CODE_COMMAND", "claude")
    try:
        root = launcher_workspace if launcher_workspace is not None else cwd
        environment = launcher_environment(launcher_environment(env, workspace=root), workspace=cwd)
        selected = resolved_launcher or resolve_launcher(name, cwd=cwd, env=environment,
            workspace=root, additional_workspace=cwd)
        for kind, args in (("version", ["--version"]), ("help", ["--help"])):
            proc = _start([name, *args], cwd, environment,
                          launcher_workspace=root, resolved_launcher=selected)
            try:
                out, err = proc.communicate(timeout=timeout)
                code = proc.returncode
            finally:
                cleanup = proc.arquilo_process_tree.terminate(reason="metadata_probe_exit", grace_seconds=.1)
                finish_cleanup(proc.arquilo_process_tree.close, cleanup)
            report["launcher"] = proc.arquilo_launcher
            report["probes"].append({"name":kind, "exit_code":code, "stderr_present":bool(err)})
            if code != 0 or cleanup.errors:
                raise ValueError("Claude CLI metadata probe failed")
            text = out.decode("utf-8")
            if kind == "version":
                if re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][\w.-]+)?(?: \(Claude Code\))?\s*", text):
                    report["version"] = text.strip()
            else:
                flags = set(re.findall(r"--[A-Za-z][A-Za-z0-9-]*", text))
                required = (*REQUIRED_FLAGS, *(('--json-schema',) if require_schema else ()),
                            *(('--effort',) if require_effort else ()))
                report["flags"] = {f:f in flags for f in required}
                if not all(report["flags"].values()):
                    raise ValueError("Missing Claude CLI options: " + ", ".join(f for f,v in report["flags"].items() if not v))
        report["status"]="PASS"
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        report["detail"] = f"{type(exc).__name__}: {exc}"
    return report


class ClaudeProtocol:
    """Per-invocation native parser. Terminal text alone is never completion."""
    def __init__(self, request):
        self.request, self.initialized, self.terminal = request, False, False
        self.tools = set(selected_tools(request))
        self.structured = None
        self.failed = False

    def accept(self, line, trace):
        # The collector still drains and archives raw bytes after an error.
        # Do not let later well-formed output revive a rejected invocation or
        # populate its accepted answer/completion fields.
        if self.failed:
            return False
        try:
            return self._accept(line, trace)
        except (ValueError, TypeError, KeyError, OverflowError):
            self.failed = True
            raise

    def _accept(self, line, trace):
        event = _strict_json(line)
        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
            raise ValueError("Malformed Claude event")
        kind = event["type"]
        if self.terminal:
            raise ValueError("Claude emitted data after its terminal result")
        if event.get("session_id") != self.request.session_id:
            raise ValueError("Claude event has missing or foreign session identity")
        if kind == "system" and event.get("subtype") == "ui_invalidate":
            # Measured native 2.1.303 pre-init UI notification, not a tool or
            # completion signal. Do not generalize this to arbitrary system data.
            if (set(event) != {"type", "subtype", "event", "uuid", "session_id"}
                    or event.get("event") != "ui.render"
                    or not isinstance(event.get("uuid"), str)):
                raise ValueError("Malformed Claude UI diagnostic")
            return False
        if kind == "result" and event.get("is_error") is True:
            # Startup failures (e.g. unavailable required sandbox) may precede
            # init. Retain their cause, but never establish completion or init.
            trace.capture["native_error"] = event
            raise ValueError("Claude native failure: " + json.dumps({
                "subtype": event.get("subtype"), "errors": event.get("errors"),
                "result": event.get("result")}, ensure_ascii=True)[:4096])
        if kind == "system" and event.get("subtype") == "init":
            if self.initialized:
                raise ValueError("Duplicate Claude init")
            if event.get("permissionMode") not in (None, "dontAsk"):
                raise ValueError("Claude did not apply dontAsk permission mode")
            permitted = self.tools | {"EndConversation"}
            if self.request.output_schema:
                permitted.add("StructuredOutput")
            actual = event.get("tools")
            if not isinstance(actual, list) or any(not isinstance(x,str) for x in actual) or set(actual)-permitted:
                raise ValueError("Unexpected native Claude tools in init")
            for field in ("mcp_servers", "plugin_errors", "mcp_server_errors", "skills", "slash_commands"):
                if event.get(field):
                    raise ValueError("Claude unexpectedly loaded or attempted an integration")
            # --safe-mode disables installed mods, not the CLI's own bundled
            # components. Two identities were measured in native 2.1.303;
            # 2.1.310 also reports cc-plugin-telemetry@builtin. Only these exact
            # builtin identities are admitted. This metadata check is NOT a
            # pre-execution interceptor or a promise that telemetry is disabled.
            plugins = event.get("plugins", [])
            known = {"cc-plugin-agents-md", "cc-plugin-plugin-authoring",
                     "cc-plugin-telemetry"}
            if not isinstance(plugins, list):
                raise ValueError("Malformed Claude component metadata")
            seen = set()
            for plugin in plugins:
                name = plugin.get("name") if isinstance(plugin, dict) else None
                if (not isinstance(plugin, dict) or set(plugin) != {"name", "path", "source"}
                        or not isinstance(name, str) or name not in known or name in seen
                        or plugin.get("path") != "builtin"
                        or plugin.get("source") != name + "@builtin"):
                    safe_name = (name if isinstance(name, str) and
                                 re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", name)
                                 else "<invalid>")
                    raise ValueError("Unqualified Claude runtime component: " + safe_name)
                seen.add(name)
            self.initialized = True
            trace.capture["verified_init"] = True
            trace.capture["runtime_components"] = plugins
            trace.capture["effective_model"] = event.get("model")
            trace.capture["effective_tools"] = actual
        elif not self.initialized:
            raise ValueError("Claude event arrived before verified init")
        elif kind == "result":
            if (event.get("subtype") != "success" or event.get("is_error") is not False
                    or event.get("permission_denials") or event.get("errors")
                    or event.get("safety_stops") or event.get("api_error_status")
                    or event.get("terminal_reason") not in (None, "completed")
                    or event.get("stop_reason") in {"max_tokens", "max_turns", "refusal", "length"}):
                raise ValueError("Claude result failed, was truncated, or contains permission denials")
            if self.request.output_schema is not None:
                self.structured = event.get("structured_output")
                if not isinstance(self.structured, dict):
                    raise ValueError("Claude structured result is missing")
                answer = json.dumps(self.structured, ensure_ascii=False, allow_nan=False)
            else:
                answer = event.get("result")
            if not isinstance(answer, str) or not answer.strip():
                raise ValueError("Claude terminal result has no usable answer")
            trace.assistant_messages.append(answer)
            trace.turn_completed = True
            trace.usage = {k:event[k] for k in ("usage", "modelUsage", "total_cost_usd", "num_turns") if k in event}
            self.terminal = True
            return True
        elif kind == "assistant":
            if event.get("error") or event.get("parent_tool_use_id") is not None:
                raise ValueError("Unexpected assistant error or subagent")
            message = event.get("message")
            if not isinstance(message, dict) or not isinstance(message.get("content"),list):
                raise ValueError("Malformed Claude assistant message")
            for block in message["content"]:
                if not isinstance(block, dict):
                    raise ValueError("Malformed Claude assistant block")
                if block.get("type") == "tool_use":
                    name = block.get("name")
                    internal_output = name == "StructuredOutput" and self.request.output_schema is not None
                    if name not in self.tools and name != "EndConversation" and not internal_output:
                        raise ValueError("Claude used a forbidden tool")
                    if name == "Bash":
                        trace.commands.append(CommandExec(str(block.get("input",{}).get("command","")),"requested"))
                    elif name in {"Write","Edit"}:
                        trace.file_changes.append(FileChange(raw={"tool":name,"input":block.get("input")}))
                elif block.get("type") not in {"text","thinking","redacted_thinking"}:
                    raise ValueError("Unknown assistant content type")
        elif kind == "system":
            if event.get("subtype") == "thinking_tokens":
                # Claude Code 2.1.310 emits bounded progress estimates while
                # thinking. This is NOT a completion, tool, billing or review
                # signal. Require exactly the SDK fields; reject attached hook
                # instructions or arbitrary metadata rather than ignoring them.
                required = {"type", "subtype", "session_id", "uuid",
                            "estimated_tokens", "estimated_tokens_delta"}
                allowed = required | {"user_message_uuid"}
                if not required.issubset(event) or not set(event).issubset(allowed):
                    raise ValueError("Malformed Claude thinking-token progress fields")
                for key in ("uuid", "user_message_uuid"):
                    if key in event and (not isinstance(event[key], str)
                                         or not 1 <= len(event[key]) <= 128):
                        raise ValueError("Malformed Claude thinking-token identifier")
                for key in ("estimated_tokens", "estimated_tokens_delta"):
                    value = event[key]
                    # Guard huge integers *before* calling math.isfinite:
                    # converting an unbounded Python int to float may overflow.
                    if (type(value) not in (int, float) or
                            not 0 <= value <= (1 << 53) or
                            (type(value) is float and not math.isfinite(value))):
                        raise ValueError("Malformed Claude thinking-token estimate")
                return False
            if event.get("subtype") not in {"api_retry", "compact_boundary", "status"}:
                # Do not silently accept hooks/integration events. Report only
                # a bounded subtype identifier, never hook output or commands,
                # so users can diagnose a native CLI change from archived JSONL.
                subtype = event.get("subtype")
                safe_subtype = (subtype if isinstance(subtype, str) and
                                re.fullmatch(r"[a-z][a-z0-9_]{0,63}", subtype)
                                else "<invalid>")
                raise ValueError("Unexpected Claude system event: subtype=" +
                                 safe_subtype + " (hooks and integration events are prohibited)")
        elif kind == "user":
            if event.get("parent_tool_use_id") is not None:
                raise ValueError("Unexpected subagent message")
        elif kind != "rate_limit_event":
            raise ValueError("Unknown Claude event type")
        return False


def execute(request: ClaudeRequest) -> TransportResult:
    request.__post_init__()
    command = build_command(request)
    trace, protocol = RunResult(), ClaudeProtocol(request)
    proc = None
    try:
        payload = initialize_capture(
            request, trace, command, backend="claude-code", session_id=request.session_id,
            answer_source="correlated Claude native terminal result",
            policy="safe-mode, trusted user settings/bundled runtime; installed hooks/MCP/skills disabled; role-scoped tools")
        reason = cancellation_reason(request)
        if reason:
            observe_stop(trace,reason)
        else:
            root = request.launcher_workspace or request.cwd
            environment = launcher_environment(launcher_environment(request.env, workspace=root),
                                               workspace=request.cwd)
            selected = resolve_launcher(command[0], cwd=request.cwd, env=environment,
                                        workspace=root, additional_workspace=request.cwd)
            compat = probe_cli(cwd=request.cwd,env=environment,require_schema=request.output_schema is not None,
                               require_effort=request.reasoning_effort is not None,
                               launcher_workspace=root, resolved_launcher=selected)
            trace.capture["decision_cli_compatibility"] = compat
            trace.capture["decision_cli_version"] = compat["version"]
            reason = cancellation_reason(request)
            if reason:
                observe_stop(trace,reason)
            elif compat["status"] != "PASS":
                raise ValueError(compat.get("detail","Claude CLI incompatible"))
            else:
                with safe_io.open_file(request.pretty_log,"a",encoding="utf-8") as f:
                    f.write(f"[claude-code] phase={request.phase} session={request.session_id} capture={trace.capture_dir}\n")
                proc = _start(command,request.cwd,environment, launcher_workspace=root,
                              resolved_launcher=selected)
                _collect_process(request,trace,payload,proc,protocol=protocol)
                if trace.execution_error is None and not trace.process_stop_triggered and request.output_last_message:
                    # Only the correlated native structured result can become the
                    # adapter-owned response file. Existing/stale paths are refused.
                    safe_io.write_bytes(request.output_last_message,trace.end_answer.encode("utf-8"),exclusive=True)
    except AgentProcessError as exc:
        trace = exc.result
    except KeyboardInterrupt:
        observe_stop(trace,"KeyboardInterrupt")
    except (OSError, ValueError, RuntimeError, UnicodeError) as exc:
        trace.execution_error = execution_error(f"Claude Code execution failed: {exc}",code="claude_execution_failed",phase=request.phase)
    finally:
        if proc is not None:
            cleanup = proc.arquilo_process_tree.terminate(reason="transport_scope_exit",grace_seconds=request.timeouts.kill_grace)
            finish_cleanup(proc.arquilo_process_tree.close,cleanup)
            trace.process_exit_code = cleanup.parent_exit_after
            trace.capture["process_tree"] = cleanup.metadata()
            if cleanup.interrupted:
                observe_stop(trace,"KeyboardInterrupt")
            if cleanup.errors and trace.execution_error is None:
                trace.execution_error=execution_error("; ".join(cleanup.errors),code="claude_cleanup_failed",phase=request.phase)
        if trace.capture_dir:
            finish_archive(request, trace, backend="Claude")
    return TransportResult(execution_result(trace,request.phase),trace)


def run_claude_exec_json(prompt,cwd,*,sandbox,output_last_message_path,raw_log,pretty_log,extra_args=(),
                        model=None,reasoning_effort=None,network_access=False,output_schema_path=None,
                        env=None,timeouts=None,config_profile=None,mcp_servers=None,**kwargs):
    validate_options("claude-code",config_profile=config_profile,extra_args=extra_args)
    validate_resources("claude-code", mcp=mcp_servers)
    environment=dict(os.environ if env is None else env)
    request=ClaudeRequest(prompt=prompt,cwd=cwd,sandbox=sandbox,env=environment,
        raw_log=raw_log,pretty_log=pretty_log,model=resolve_model(model,backend="claude-code",environ=environment),
        reasoning_effort=resolve_effort(reasoning_effort,backend="claude-code",environ=environment),
        network_access=network_access,output_schema=output_schema_path,output_last_message=output_last_message_path,
        timeouts=timeouts or TransportTimeouts(),**kwargs)
    return execute(request).trace
