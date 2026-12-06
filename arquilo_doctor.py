# Copyright 2026 Alexander Bernert
# SPDX-License-Identifier: Apache-2.0
"""Lokale Diagnose; --check-decide prüft Decide und kann Modellkosten verursachen."""
from __future__ import annotations

from prompt_config import PromptConfig, PromptConfigError, load_prompt_config
from controller_state import default_state_root

import argparse
from contextlib import redirect_stdout, redirect_stderr
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Mapping, Sequence
from uuid import uuid4

from codex_launcher import CodexLauncher, resolve_launcher
from codex_transport import TransportTimeouts, metadata_probe_arguments, probe_cli_metadata
import codex_policy
import agent_backend
from runtime_files import validate_path


REQUIRED_EXEC_FLAGS = codex_policy.DECISION_REQUIRED_EXEC_FLAGS
PROBE_TIMEOUT_SECONDS = 10
DECIDE_TIMEOUT_SECONDS = 120


def _decision_probe(*, workspace: Path, launcher: CodexLauncher | str, env: Mapping[str, str],
                    model: str | None, reasoning_effort: str | None, timeout: float,
                    model_provider: str | None = None, config_profile: str | None = None,
                    prompt_config: PromptConfig | None = None, backend: str = "codex") -> dict:
    """One public Decide call with normal isolation, validation and full logs.

    A valid but wrong choice is a failed smoke test. Never retry, weaken the
    policy, or echo arbitrary model/provider diagnostics into the report.
    """
    prompts = load_prompt_config(prompt_config)
    import decide
    from decision_request import DecisionRequest

    probe = {"status": "FAIL", "model_calls": 0, "archive": None,
             "timeout_seconds": timeout, "max_attempts": 1,
             "detail": "Decide-Funktionsprobe fehlgeschlagen; Archiv und lokale Einrichtung prüfen."}
    try:
        request = DecisionRequest(
            question=prompts.render("doctor_question"), prompt_config=prompts,
            options=("FOUR", "FIVE"), context=(), run_id=f"doctor-{uuid4().hex}",
            task_id="decide-smoke", phase="diagnostic", attempt_id="1",
            model=model, reasoning_effort=reasoning_effort,
        )
        settings = decide.DecisionExecSettings(
            project_root=workspace, env=env, backend=backend,
            model_provider=model_provider, config_profile=config_profile,
            log_root=workspace / agent_backend.logs_name(backend) / "arquilo_doctor",
            launcher=launcher if isinstance(launcher, str) else launcher.source,
            timeouts=TransportTimeouts(total=timeout), max_attempts=1,
            process_stop_path=workspace / "process_stop",
        )
        # The transport retains full raw streams and readable logs itself. Its
        # console echo would corrupt --json and expose arbitrary provider text.
        with open(os.devnull, "w", encoding="utf-8") as console, \
                redirect_stdout(console), redirect_stderr(console):
            call = decide.run_decision(request, settings=settings)
        probe["archive"] = str(call.directory) if call.directory is not None else None
        probe["model"] = call.request.model if call.request is not None else model
        probe["reasoning_effort"] = reasoning_effort
        probe["model_provider"] = model_provider
        probe["config_profile"] = config_profile
        if backend == "freehand":
            from freehand_decision import CONFIGURATION_POLICY
            probe["configuration_policy"] = CONFIGURATION_POLICY
        else:
            probe["configuration_policy"] = "inherit-trusted-host"
        probe["model_calls"] = sum(
            row.attempt is not None and "launcher" in row.attempt.result.trace.capture
            for row in call.attempts
        )
        if call.result.valid and call.result.option == "FOUR":
            probe.update(status="PASS", detail="Decide: erwartete Auswahl, gültige Antwort und vollständiges Archiv.")
        elif call.result.valid:
            probe["error_code"] = "doctor_decide_wrong_answer"
        else:
            failure = call.result.failure or (call.result.execution.failure if call.result.execution else None)
            probe["error_code"] = failure.code if failure else "decision_cancelled"
    except KeyboardInterrupt:
        probe["error_code"] = "decision_cancelled"
    except (OSError, ValueError, RuntimeError) as exc:
        probe.update(error_code="doctor_decide_setup_failed", error_type=type(exc).__name__)
    return probe


def _probe(name: str, launcher: CodexLauncher, *, cwd: Path, env: Mapping[str, str]) -> tuple[dict, str]:
    argv = [*launcher.argv, *metadata_probe_arguments(name)]
    record = {"argv": argv, "status": "FAIL", "exit_code": None,
              "timeout_seconds": PROBE_TIMEOUT_SECONDS}
    try:
        result = probe_cli_metadata(probe=name, launcher=(launcher.source,), cwd=cwd,
                                    env=env, timeout=PROBE_TIMEOUT_SECONDS)
        record.update(exit_code=result.returncode, stderr_present=bool(result.stderr))
        # Do not expose arbitrary CLI diagnostics/configuration (or credentials).
        output = result.stdout
        record["status"] = "PASS" if result.returncode == 0 else "FAIL"
        if result.returncode:
            record["error"] = "CLI-Leseprobe fehlgeschlagen; Installation/Konfiguration prüfen."
        return record, output
    except subprocess.TimeoutExpired:
        record["error"] = "CLI-Leseprobe überschritt das Zeitlimit; keine Wiederholung."
    except (OSError, UnicodeError) as exc:
        record["error"] = f"CLI-Leseprobe nicht lesbar/ausführbar ({type(exc).__name__})."
    except KeyboardInterrupt:
        record.update(error="Diagnose abgebrochen; keine weiteren CLI-Proben.", interrupted=True)
    return record, ""


def _freehand_report(*, workdir, todo_file, env, check_decide, model,
                     reasoning_effort, decide_timeout, prompts) -> dict:
    from freehand_transport import probe_cli

    environment = dict(os.environ if env is None else env)
    todo = Path(todo_file).expanduser().resolve() if todo_file is not None else None
    workspace = Path(workdir or (todo.parent if todo else Path.cwd())).expanduser().resolve()
    report = {
        "backend": "freehand", "schema_version": "arquilo.freehand.doctor.v1",
        "status": "FAIL", "checks_status": "FAIL", "model_calls": 0,
        "arquilo_version": (Path(__file__).parent / "VERSION").read_text(encoding="utf-8").strip(),
        "paths": {"workdir": str(workspace), "runner_state_root": str(default_state_root())},
        "checks": [], "probes": [], "exec_flags": {}, "launcher": None, "freehand_version": None,
        "prompt_config": prompts.metadata(), "decision_probe": {"status": "NOT_RUN", "requested": check_decide},
        "not_verified": ["Production and review model behavior"],
    }
    if not workspace.is_dir() or (todo is not None and not todo.is_file()):
        report["checks"].append({"name": "paths", "status": "FAIL", "detail": "Workspace or task file missing"})
        return report
    probe = probe_cli(cwd=workspace, env=environment, require_effort=reasoning_effort is not None)
    report.update(freehand_version=probe.get("version"), launcher=probe.get("launcher"),
                  probes=probe["probes"], exec_flags=probe["flags"])
    report["checks"].append({"name": "freehand_cli", "status": probe["status"],
                             "detail": probe.get("detail", "Freehand headless CLI and execution prerequisites")})
    if probe["status"] != "PASS":
        return report
    if check_decide:
        decision = _decision_probe(
            workspace=workspace, launcher=report["launcher"]["source"], env=environment,
            model=model, reasoning_effort=reasoning_effort, timeout=decide_timeout,
            prompt_config=prompts, backend="freehand",
        )
        report["decision_probe"] = decision | {"requested": True}
        report["model_calls"] = decision["model_calls"]
        report["checks"].append({"name": "decide", "status": decision["status"], "detail": decision["detail"]})
        if decision["status"] != "PASS":
            return report
    else:
        report["not_verified"].append("Freehand authentication and model access")
    report.update(status="QUALIFIED", checks_status="PASS")
    return report


def collect_report(*, workdir: Path | None = None, todo_file: Path | None = None,
                   env: Mapping[str, str] | None = None, check_decide: bool = False,
                   model: str | None = None, reasoning_effort: str | None = None,
                   model_provider: str | None = None, config_profile: str | None = None,
                   decide_timeout: float = DECIDE_TIMEOUT_SECONDS, backend: str = "codex",
                   prompt_config: PromptConfig | str | Path | None = None) -> dict:
    """Resolve paths like run_todos; metadata by default, Decide only by opt-in.

    No profile command, task, authentication read, configuration write or model
    transport call without check_decide. A successful functional test proves the
    effective Codex model's Decide contract, not general model quality or OS isolation.
    """
    prompts = load_prompt_config(prompt_config)
    if type(check_decide) is not bool:
        raise ValueError("check_decide muss bool sein.")
    if (type(decide_timeout) not in (int, float) or not math.isfinite(decide_timeout)
            or decide_timeout <= 0):
        raise ValueError("decide_timeout muss eine endliche positive Sekundenzahl sein.")
    codex_policy.validate_model_provider(model_provider)
    codex_policy.validate_config_profile(config_profile)
    if not check_decide and (model is not None or reasoning_effort is not None
                             or model_provider is not None or config_profile is not None
                             or decide_timeout != DECIDE_TIMEOUT_SECONDS):
        raise ValueError("Decide-Optionen benötigen --check-decide.")
    agent_backend.validate_options(backend, model_provider=model_provider, config_profile=config_profile)
    if backend == "freehand":
        return _freehand_report(workdir=workdir, todo_file=todo_file, env=env, check_decide=check_decide,
            model=model, reasoning_effort=reasoning_effort, decide_timeout=decide_timeout, prompts=prompts)
    if backend == "claude-code":
        from claude_doctor import collect_report as claude_report
        return claude_report(workdir=workdir, todo_file=todo_file, env=env, check_decide=check_decide,
            model=model, reasoning_effort=reasoning_effort, decide_timeout=decide_timeout, prompt_config=prompts)
    environment = dict(os.environ if env is None else env)
    root = Path(__file__).resolve().parent
    report = {
        "schema_version": "arquilo.doctor.v2",
        "recorded_at": datetime.now().astimezone().isoformat(),
        "status": "FAIL", "checks_status": "FAIL",
        "python": {"version": sys.version.split()[0], "executable": sys.executable,
                   "platform": sys.platform, "minimum": "3.11"},
        "arquilo_version": None, "codex_version": None, "launcher": None,
        "codex_compatibility": "functional_contract",
        "paths": {"installation": str(root), "caller_cwd": str(Path.cwd())},
        "checks": [], "probes": [], "exec_flags": {},
        "configuration_policy": "inherit-trusted-host",
        "model_calls": 0,
        "prompt_config": prompts.metadata(),
        "decision_probe": {"status": "NOT_RUN", "requested": check_decide,
                           "detail": "Funktionsprobe nur mit --check-decide; kann Modellkosten verursachen."},
        "not_verified": ["Decide-Funktion, Codex-Anmeldung und Modellzugang", "native Sandboxwirkung",
                         "Windows-Sandbox-Einrichtung", "Live-Werkzeugausführung und andere Modellaufgaben"],
        "notes": ["CLI-Version ist Metadatum; keine Versionsliste oder Mindestversion.",
                  "Ohne --check-decide nur --version und exec --help, kein Modellprompt.",
                  "--check-decide: höchstens ein Modellaufruf; keine automatische Wiederholung.",
                  "Modell/Provider/Profil/Effort: ohne expliziten Override entscheidet die bestehende Codex-Konfiguration.",
                  "CODEX_HOME, Provider-, Proxy- und Zertifikatsumgebung werden vom Host übernommen.",
                  "Decide fordert read-only/never an; Tool-Events werden nicht als Entscheidung akzeptiert.",
                  "Konfigurierte Tools/Hooks bleiben vertrauenswürdige Host-Konfiguration; kein präventiver No-Tools-Nachweis.",
                  "Keine Auth-Datei oder Umgebungs-/Konfigurationsdumps im Bericht.",
                  "ToDo-Inhalt und Profil-Preflight separat mit --dry-run prüfen.",
                  "Runner logs live under the default external controller state root (or --state-dir); the runner prints the exact per-plan path.",
                  "CLI-Stderr wird nur als vorhanden markiert; keine geheimen Fehlertexte ausgeben."],
    }

    def check(name: str, passed: bool, detail: str) -> None:
        report["checks"].append({"name": name, "status": "PASS" if passed else "FAIL", "detail": detail})

    check("python", sys.version_info >= (3, 11), "Python >=3.11 erforderlich.")
    try:
        report["arquilo_version"] = (root / "VERSION").read_text(encoding="utf-8").strip()
        check("runtime_version", bool(report["arquilo_version"]), "VERSION aus dieser Installation.")
    except (OSError, UnicodeError):
        check("runtime_version", False, "VERSION fehlt oder ist nicht als UTF-8 lesbar.")
    try:
        for value in (workdir, todo_file):
            if value is not None:
                validate_path(value)
        todo = todo_file.expanduser().resolve() if todo_file is not None else None
        workspace = workdir.expanduser().resolve() if workdir is not None else (todo.parent if todo else Path.cwd())
        report["paths"].update(workdir=str(workspace), todo_file=str(todo) if todo else None,
                               logs=str(workspace / ".codex_runs"),
                               runner_state_root=str(default_state_root()))
        check("workdir", workspace.is_dir(), "Workspace muss bereits als Verzeichnis vorhanden sein.")
        if todo is not None:
            check("todo_file", todo.is_file(), "ToDo-Datei muss vorhanden sein; keine Inhaltsprüfung im Doctor.")
        if not all(item["status"] == "PASS" for item in report["checks"]):
            return report
        launcher = resolve_launcher("codex", cwd=workspace, env=environment)
        report["launcher"] = launcher.metadata()
        check("launcher", True, "Shellfreier Runtime-Resolver; unter Windows EXE oder geprüfter npm-Wrapper.")
    except (OSError, ValueError, RuntimeError) as exc:
        check("paths_or_launcher", False, str(exc))
        return report

    outputs = {name: "" for name in ("version", "help")}
    for name in ("version", "help"):
        record, output = _probe(name, launcher, cwd=workspace, env=environment)
        record["name"] = name
        report["probes"].append(record)
        check("probe_" + name, record["status"] == "PASS", record.get("error", "Lokale CLI-Leseprobe."))
        outputs[name] = output if record["status"] == "PASS" else ""
        if record.get("interrupted"):
            report["interrupted"] = True
            break
    version = outputs["version"].strip()
    if re.fullmatch(r"codex-cli [0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.-]+)?", version):
        report["codex_version"] = version
    # Unknown version banners are not a compatibility verdict; do not expose
    # arbitrary output (potential credentials) when the banner is unrecognised.
    flags = codex_policy.exec_help_flags(outputs["help"])
    required_flags = codex_policy.decision_required_flags(model=model, config_profile=config_profile)
    report["exec_flags"] = {flag: flag in flags for flag in required_flags}
    check("exec_flags", all(report["exec_flags"].values()), "Alle benötigten Exec-Schalter im lokalen --help.")
    if check_decide and all(item["status"] == "PASS" for item in report["checks"]):
        report["decision_probe"] = _decision_probe(
            workspace=workspace, launcher=launcher, env=environment, model=model,
            reasoning_effort=reasoning_effort, timeout=decide_timeout,
            model_provider=model_provider, config_profile=config_profile, prompt_config=prompts,
        ) | {"requested": True}
        report["model_calls"] = report["decision_probe"]["model_calls"]
        passed = report["decision_probe"]["status"] == "PASS"
        check("decide", passed, report["decision_probe"]["detail"])
        if passed:
            report["not_verified"].remove("Decide-Funktion, Codex-Anmeldung und Modellzugang")
            report["not_verified"].append("Weitere Modelle und allgemeine Modellurteilsgüte")
    elif check_decide:
        report["decision_probe"]["detail"] = "Nicht ausgeführt: lokale Voraussetzungen fehlen oder Diagnose abgebrochen."
    if all(item["status"] == "PASS" for item in report["checks"]):
        report.update(status="QUALIFIED", checks_status="PASS")
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    agent_backend.add_backend_argument(parser)
    parser.add_argument("--workdir", type=Path, help="Vorhandener Projektworkspace; Standard: ToDo-Ordner, sonst cwd.")
    parser.add_argument("--todo-file", type=Path, help="Optionaler Pfad zur bestehenden ToDo-Datei.")
    parser.add_argument("--json", action="store_true", help="Strukturierten Bericht auf stdout ausgeben, auch bei Fehlern.")
    parser.add_argument("--check-decide", action="store_true",
                        help="Decide tatsächlich prüfen: höchstens ein Modellaufruf, kann Kosten verursachen.")
    parser.add_argument("--model", help="Expliziter Modell-Override für --check-decide; ohne Angabe übergibt ARQUILO kein --model und Codex/Provider wählt den Default.")
    parser.add_argument("--model-provider", help="Optionaler Provider-ID-Override; Standard aus Codex-Konfiguration.")
    parser.add_argument("--profile", dest="config_profile", help="Optionales vorhandenes Codex-Profil; keine automatische Auswahl.")
    parser.add_argument("--reasoning-effort", choices=("none", "minimal", "low", "medium", "high", "xhigh", "max"),
                        help="Reasoning-Effort für --check-decide.")
    parser.add_argument("--decide-timeout", type=float, default=None,
                        help=f"Zeitlimit der Funktionsprobe in Sekunden (Standard {DECIDE_TIMEOUT_SECONDS}, plus Metadaten/Prozessbereinigung).")
    parser.add_argument("--prompt-config", default="default", metavar="default|de|en|FILE",
                        help="TOML prompt catalog for the optional live diagnostic.")
    args = parser.parse_args(argv)
    try:
        prompts = load_prompt_config(args.prompt_config)
    except PromptConfigError as exc:
        parser.error(str(exc))
    if not args.check_decide and any(value is not None for value in (args.model, args.reasoning_effort, args.decide_timeout, args.model_provider, args.config_profile)):
        parser.error("Modell-, Provider-, Profil-, Effort- und Timeout-Overrides benötigen --check-decide.")
    if args.decide_timeout is not None and (not math.isfinite(args.decide_timeout) or args.decide_timeout <= 0):
        parser.error("--decide-timeout muss eine endliche positive Sekundenzahl sein.")
    try:
        report = collect_report(
            backend=args.backend, workdir=args.workdir, todo_file=args.todo_file, check_decide=args.check_decide,
            model=args.model, reasoning_effort=args.reasoning_effort, model_provider=args.model_provider,
            config_profile=args.config_profile, prompt_config=prompts,
            decide_timeout=DECIDE_TIMEOUT_SECONDS if args.decide_timeout is None else args.decide_timeout,
        )
    except ValueError as exc:
        parser.error(str(exc))
    if args.backend in {"claude-code", "freehand"}:
        if args.json:
            print(json.dumps(report, ensure_ascii=True, indent=2))
        else:
            name = "Freehand" if args.backend == "freehand" else "Claude"
            version = report.get(args.backend.replace("-", "_") + "_version") or "unavailable"
            print(f"ARQUILO Doctor: {report['status']} | backend={args.backend} | {name} {version}")
            for check in report['checks']:
                print(f"[{check['status']}] {check['name']}: {check['detail']}")
            print("Not verified: " + "; ".join(report['not_verified']))
            if report["decision_probe"].get("archive"):
                print("Decide archive: " + report["decision_probe"]["archive"])
            prefix = "Codex: not used. " if args.backend == "claude-code" else ""
            print(prefix + "Model calls: " + str(report['model_calls']))
        return 0 if report['checks_status'] == 'PASS' else 1
    if args.json:
        print(json.dumps(report, ensure_ascii=True, indent=2))
    else:
        print(f"ARQUILO Doctor: {report['status']} (lokale Prüfungen: {report['checks_status']})")
        print(f"Python: {report['python']['version']} ({report['python']['executable']})")
        print(f"ARQUILO: {report['arquilo_version']}; Codex: {report['codex_version'] or 'nicht erkannt'}")
        for key, value in report["paths"].items():
            print(f"{key}: {value}")
        if report["launcher"]:
            print(f"Codex-Launcher: {report['launcher']['source']} ({report['launcher']['kind']})")
        for flag, supported in report["exec_flags"].items():
            print(f"Exec {flag}: {'vorhanden' if supported else 'fehlt'}")
        for check in report["checks"]:
            print(f"[{check['status']}] {check['name']}: {check['detail']}")
        if any(probe.get("stderr_present") for probe in report["probes"]):
            print("CLI hat Diagnosehinweise auf stderr ausgegeben; Details lokal prüfen.")
        print("Decide-Konfiguration: bestehende Codex-Hostkonfiguration; keine automatische Modell-/Providerwahl.")
        print("Nicht verifiziert: " + "; ".join(report["not_verified"]))
        probe = report["decision_probe"]
        print(f"Decide: {probe['status']}. {probe['detail']}")
        if probe.get("error_code"):
            print(f"Decide-Fehler: {probe['error_code']}")
        if probe.get("archive"):
            print(f"Decide-Archiv: {probe['archive']}")
        print(f"Modellaufrufe (gestartete Exec-Prozesse): {report['model_calls']}. JSON-Details: --json.")
    return 0 if report["checks_status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
