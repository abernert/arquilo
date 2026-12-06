# Copyright 2026 Alexander Bernert
# SPDX-License-Identifier: Apache-2.0
"""Confine the Bash tool used by the qualified Freehand 0.1.2 CLI.

The native provider client runs outside the project. Its only model-callable
command is bash, resolved via PATH by this specific upstream release. Its
shell wrapper has a fixed Docker exec target. Only the task folder, an optional
frozen review candidate and a disposable transcript mirror enter the container.
"""
from __future__ import annotations

from contextlib import contextmanager
import csv
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import uuid


def _check_home(env, roots):
    import safe_io
    from host_launcher import trusted_path

    configured = env.get("FREEHAND_HOME") or str(Path(env.get("HOME") or Path.home()) / ".freehand")
    for root in roots:
        home = trusted_path(configured, workspace=root)
        for name in ("config.json", "auth.json", "auth.lock", "host_id", "sessions", "trace", "models.json"):
            trusted_path(home / name, workspace=root)
    try:
        config = json.loads(safe_io.read_text(home / "config.json"))
    except FileNotFoundError:
        config = {}
    if not isinstance(config, dict):
        raise ValueError("Freehand config.json must contain an object")
    if (config.get("hooks") or config.get("mcp_servers") or (home / "AGENTS.md").exists()
            or any((home / "skills").glob("*/SKILL.md"))):
        raise ValueError("Use a FREEHAND_HOME without native hooks, MCP, AGENTS.md or skills for ARQUILO")
    # The native per-model overlay accepts arbitrary session keys, including
    # workdir; permit only its documented model-level options.
    allowed = {"context_window", "max_output_tokens", "request_extra", "service_tier", "reasoning_effort"}
    options = config.get("model_options") or {}
    if not isinstance(options, dict) or any(not isinstance(v, dict) or set(v) - allowed for v in options.values()):
        raise ValueError("Unsupported Freehand model_options in FREEHAND_HOME")
    return home


def _docker(env, cwd):
    from host_launcher import resolve_executable
    cli = str(resolve_executable("docker", workspace=cwd, env=env))
    image = env.get("ARQUILO_FREEHAND_IMAGE") or "python:3.11-slim"
    if image.startswith("-") or any(c.isspace() for c in image):
        raise ValueError("Invalid ARQUILO_FREEHAND_IMAGE reference")
    try:
        output = subprocess.run([cli, "image", "inspect", "--format", "{{.Id}}", image],
                                cwd="/", env=env, capture_output=True, text=True, timeout=12, check=True)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"Docker must be running with a local Bash image. Prepare it with: docker pull {image}") from exc
    image_id = output.stdout.strip()
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
        raise ValueError("Docker returned an invalid local image ID")
    return cli, image_id


def check_boundary(env, *, cwd):
    _check_home(env, [cwd])
    _docker(env, cwd)


def _mount(source, target, *, readonly):
    # --mount uses CSV fields, including when a macOS/Linux pathname contains a comma.
    row = io.StringIO(newline="")
    fields = ["type=bind", f"source={source}", f"target={target}", "bind-recursive=disabled"]
    if readonly:
        fields.append("readonly")
    csv.writer(row).writerow(fields)
    return row.getvalue().rstrip("\r\n")


def _cli(cli, args, env):
    result = subprocess.run([cli, *args], env=env, cwd="/", capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise ValueError(f"Docker {args[0]} failed: {result.stderr.strip()[:500]}")


@contextmanager
def freehand_environment(env, *, cwd, sandbox, network_access, decision_only,
                         launcher_workspace=None, review_snapshot=None):
    import safe_io
    from host_launcher import trusted_path

    work = Path(cwd).resolve(strict=True)
    root = Path(launcher_workspace or work).resolve(strict=True)
    if sandbox not in {"workspace-write", "read-only"} or (decision_only and sandbox != "read-only"):
        raise ValueError("Invalid Freehand sandbox")
    home = _check_home(env, [root, work])
    tmp = Path(tempfile.gettempdir()).resolve()
    for path in (root, work):
        trusted_path(tmp, workspace=path)
    # Native Freehand's git/context discovery sees only this empty folder. It
    # does not traverse project skill files, even for an untrusted repository.
    with tempfile.TemporaryDirectory(prefix="arquilo-freehand-", dir=tmp) as name:
        private = Path(name)
        bin_dir = private / "bin"
        host_cwd = private / "cwd"
        bin_dir.mkdir()
        host_cwd.mkdir()
        child = dict(env, FREEHAND_HOME=str(home), PATH=str(bin_dir) + os.pathsep + env.get("PATH", ""))
        child["GIT_CEILING_DIRECTORIES"] = str(private)
        for key in ("GIT_DIR", "GIT_WORK_TREE", "FREEHAND_SESSION", "BASH_ENV", "ENV"):
            child.pop(key, None)
        wrapper = bin_dir / "bash"
        if decision_only:
            wrapper.write_text("#!/bin/sh\nexit 126\n", encoding="utf-8")
            wrapper.chmod(0o700)
            yield child, host_cwd
            return

        cli, image = _docker(env, root)
        trusted_path(cli, workspace=work)
        container = "arquilo-freehand-" + uuid.uuid4().hex
        mirror = private / "transcripts"
        mirror.mkdir()
        # Only the mirror enters Docker. Freehand's native home, auth locks,
        # provider credentials, CLI, controller code and sockets stay outside.
        sessions = home / "sessions"
        mounts = [_mount(work, work, readonly=sandbox == "read-only"), _mount(mirror, sessions, readonly=False)]
        if review_snapshot is not None:
            if sandbox != "read-only":
                raise ValueError("A Freehand review snapshot requires a read-only workspace")
            snapshot = Path(review_snapshot).resolve(strict=True)
            if not snapshot.is_dir():
                raise ValueError("Missing Freehand review snapshot")
            mounts.append(_mount(snapshot, snapshot, readonly=True))
        # Stage a controller-owned shim outside both workspace and container.
        # The model controls one argv element following -lc, never Docker args.
        shutil.copyfile(__file__, private / "tool.py")
        shutil.copyfile(safe_io.__file__, private / "safe_io.py")
        (private / "tool.json").write_text(json.dumps({"cli": cli, "container": container,
            "sessions": str(sessions), "mirror": str(mirror)}), encoding="utf-8")
        wrapper.write_text("#!/bin/sh\nexec " + shlex.join([sys.executable, "-I", str(private / "tool.py")])
                           + ' "$@"\n', encoding="utf-8")
        wrapper.chmod(0o700)
        args = ["create", "--name", container, "--pull=never", "--read-only", "--cap-drop=ALL",
                "--security-opt=no-new-privileges", "--user", f"{os.getuid()}:{os.getgid()}",
                "--network", "bridge" if network_access and sandbox == "workspace-write" else "none",
                "--workdir", str(work), "--env", "HOME=/tmp", "--tmpfs", "/tmp:rw,nosuid,nodev,mode=1777"]
        for mount in mounts:
            args.extend(("--mount", mount))
        args.extend(["--entrypoint", "/bin/bash", image, "-c", "exec sleep infinity"])
        # The name is unique even if the client loses the create response.
        try:
            _cli(cli, args, env)
            _cli(cli, ["start", container], env)
            yield child, host_cwd
        finally:
            removal = subprocess.run([cli, "rm", "--force", container], env=env, cwd="/",
                                     capture_output=True, text=True, timeout=30)
            if removal.returncode and "No such container" not in removal.stderr:
                raise RuntimeError(f"Could not remove Freehand tool container {container}: {removal.stderr[:300]}")


# Executed only by the private PATH wrapper for Freehand 0.1.2's Bash tool.
def _shell(argv):
    sys.path.insert(0, str(Path(__file__).parent))
    import safe_io

    if len(argv) != 2 or argv[0] != "-lc":
        raise ValueError("Unexpected Freehand bash invocation")
    cfg = json.loads(Path(__file__).with_name("tool.json").read_text(encoding="utf-8"))
    session = Path(os.environ["FREEHAND_SESSION"])
    if session.parent != Path(cfg["sessions"]) or not re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{6}", session.name):
        raise ValueError("Invalid Freehand session directory")
    native = session / "transcript.json"
    mirrored = Path(cfg["mirror"]) / session.name / "transcript.json"
    original = safe_io.read_bytes(native)
    safe_io.write_bytes(mirrored, original)
    # Freehand archives long command outputs and points the model to them. A
    # session gets only its own previous outputs, copied once into the mirror.
    current_output = os.fstat(1)
    for src in (session / "log" / "outputs").glob("*.txt"):
        if not re.fullmatch(r"t\d+_c\d+\.txt", src.name):
            continue
        # Upstream has already created the current command's file and routed
        # our stdout there. Its contents are complete only on the next call.
        if os.path.samestat(src.stat(), current_output):
            continue
        dst = mirrored.parent / "log" / "outputs" / src.name
        if not os.path.lexists(dst):
            with safe_io.open_file(src, "rb") as inp, safe_io.open_file(dst, "xb") as out:
                shutil.copyfileobj(inp, out)
    status = subprocess.call([cfg["cli"], "exec", "--env", f"FREEHAND_SESSION={session}",
                              cfg["container"], "/bin/bash", "-lc", argv[1]])
    with safe_io.open_file(mirrored, "rb") as stream:
        edited = stream.read(64 * 1024 * 1024 + 1)
    if len(edited) > 64 * 1024 * 1024:
        raise ValueError("Freehand transcript exceeds 64 MiB")
    if edited != original:
        safe_io.write_bytes(native, edited)
    return status


if __name__ == "__main__":
    sys.exit(_shell(sys.argv[1:]))
