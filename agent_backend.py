# Copyright 2026 Alexander Bernert
# SPDX-License-Identifier: Apache-2.0
"""Explicit run-wide backend selection. No import-time configuration or fallback."""
from __future__ import annotations
from typing import Mapping
import os
from runtime_config import optional_text

BACKENDS = ("codex", "claude-code", "freehand")
BACKEND_LABELS = {"codex": "Codex", "claude-code": "Claude Code", "freehand": "Freehand"}


def validate_backend(value: str) -> str:
    if value not in BACKENDS:
        extra = " OpenCode is reserved for a later release." if value in {"open-code", "opencode"} else ""
        raise ValueError(f"Unsupported backend {value!r}; choose one of {', '.join(BACKENDS)}." + extra)
    return value


def validate_options(backend: str, *, config_profile=None, extra_args=(), model_provider=None,
                     trusted_codex_home=None) -> None:
    validate_backend(backend)
    if backend != "codex" and (config_profile is not None or extra_args or
                               model_provider is not None or trusted_codex_home is not None):
        raise ValueError(f"{BACKEND_LABELS[backend]} does not accept Codex profiles/providers/HOME or raw extra arguments. "
                         "Configure the selected runtime and its provider directly.")


def resolve_model(value: str | None, *, backend: str, environ: Mapping[str, str] | None = None) -> str | None:
    validate_backend(backend)
    if backend == "codex":
        from runtime_config import resolve_model as codex_model
        return codex_model(value, environ=environ)
    env = os.environ if environ is None else environ
    prefix = backend.upper().replace("-", "_")
    return optional_text(value) or optional_text(env.get(f"ARQUILO_{prefix}_MODEL"))


def resolve_effort(value: str | None, *, backend: str, environ: Mapping[str, str] | None = None) -> str | None:
    validate_backend(backend)
    if backend == "codex":
        from runtime_config import resolve_reasoning_effort
        return resolve_reasoning_effort(value, environ=environ)
    env = os.environ if environ is None else environ
    prefix = backend.upper().replace("-", "_")
    result = optional_text(value) or optional_text(env.get(f"ARQUILO_{prefix}_REASONING_EFFORT"))
    levels = ("low", "medium", "high", "xhigh", "max")
    if result is not None and result not in levels:
        raise ValueError(f"{BACKEND_LABELS[backend]} effort must be one of {', '.join(levels)}.")
    return result


def decision_source(backend: str) -> str:
    """Stable decision provenance used by AutoBuild summaries and their validator."""
    return {"codex": "codex_exec", "claude-code": "claude_code", "freehand": "freehand"}[validate_backend(backend)]


def logs_name(backend: str) -> str:
    return ".codex_runs" if validate_backend(backend) == "codex" else ".arquilo_runs"


def add_backend_argument(parser) -> None:
    parser.add_argument("--backend", choices=BACKENDS, default="codex",
                        help="Agent runtime for ALL phases including review and Decide (default: codex).")


def validate_resources(backend: str, *, mcp=None, review_mcp=None) -> None:
    """Reject unsupported named integrations before any selected backend runs."""
    validate_backend(backend)
    if backend != "codex":
        from task_resources import ResourceError, selection
        if selection(mcp) or selection(review_mcp):
            raise ResourceError(
                f"Named MCP selections are not supported by the {BACKEND_LABELS[backend]} backend. "
                "Use --mcp none --review-mcp none; no Codex fallback or native MCP inheritance is allowed.")
