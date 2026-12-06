# Copyright 2026 ARQUILO contributors
# SPDX-License-Identifier: Apache-2.0
"""Run a Freehand decision in a fresh directory with shell access disabled."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile

from agent_backend import resolve_effort, resolve_model
from agent_types import TransportTimeouts
from decision_request import DecisionRequest, checked_text
from decision_response import response_schema
from host_launcher import launcher_environment
from runtime_files import native_path


CONFIGURATION_POLICY = (
    "Freehand provider configuration and native credentials; isolated host working directory; "
    "model shell disabled for Decide"
)


def decision_prompt(request: DecisionRequest) -> str:
    """Freehand receives the output contract in-band. Its summary is validated locally."""
    schema = json.dumps(response_schema(request), ensure_ascii=False, separators=(",", ":"))
    prompt = f"<required_response_json_schema>\n{schema}\n</required_response_json_schema>\n\n{request.to_prompt()}"
    return checked_text(prompt, field="request", limit=request.max_input_bytes)


def execute_attempt(request, *, project_root, env, raw_log, pretty_log, temp_root=None,
                    launcher=None, output_schema=None, output_last_message=None, timeouts=None,
                    process_stop_path=None, cancel_requested=None, launcher_workspace=None):
    from decision_exec import DecisionAttempt
    from freehand_transport import FreehandRequest, execute, resolve_launcher

    prompt = decision_prompt(request)
    project = native_path(project_root, label="Decide project root")
    root = native_path(launcher_workspace or project, label="Decide launcher workspace")
    base = native_path(temp_root or tempfile.gettempdir(), label="Decide temp root")
    if not base.is_dir() or base.is_relative_to(project) or base.is_relative_to(root):
        raise ValueError("Freehand Decide temp root must exist outside the workspace")
    if any((parent / ".git").exists() for parent in (base, *base.parents)):
        raise ValueError("Freehand Decide temp root must be outside a Git working tree")

    environment = launcher_environment(launcher_environment(env, workspace=root), workspace=project)
    command = environment.get("ARQUILO_FREEHAND_COMMAND", "freehand") if launcher is None else launcher
    cwd = Path(tempfile.mkdtemp(prefix="arquilo-freehand-decide-", dir=base))
    try:
        selected = resolve_launcher(command, cwd=cwd, env=environment, workspace=root, additional_workspace=project)
        environment["ARQUILO_FREEHAND_COMMAND"] = str(selected)
        for path in (raw_log, pretty_log, output_schema, output_last_message):
            if path is not None and (not Path(path).is_absolute() or Path(path).resolve().is_relative_to(cwd)):
                raise ValueError("Decide artifact paths must be absolute and outside its working directory")
        call = FreehandRequest(
            prompt=prompt, cwd=cwd, env=environment, launcher_workspace=root,
            raw_log=raw_log, pretty_log=pretty_log, output_last_message=output_last_message,
            model=resolve_model(request.model, backend="freehand", environ=env),
            reasoning_effort=resolve_effort(request.reasoning_effort, backend="freehand", environ=env),
            phase=request.phase, sandbox="read-only", decision_only=True, network_access=False,
            timeouts=timeouts or TransportTimeouts(total=120),
            process_stop_path=process_stop_path, cancel_requested=cancel_requested,
        )
    except Exception:
        cwd.rmdir()
        raise
    return DecisionAttempt(cwd, execute(call))
