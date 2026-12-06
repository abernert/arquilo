# Copyright 2026 Alexander Bernert
# SPDX-License-Identifier: Apache-2.0
"""Offline Freehand 0.1.2 CLI fixture. Its sibling file selects one test scenario."""
import argparse
import json
import os
from pathlib import Path
import sys
import uuid


def emit(kind, **fields):
    print(json.dumps({"type": kind, **fields}), flush=True)


def main():
    parser = argparse.ArgumentParser(prog="freehand")
    parser.add_argument("--version", action="version", version="freehand 0.1.2")
    parser.add_argument("-p", "--print", required=True, help="use -p - to read the task from stdin")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--model")
    parser.add_argument("--effort")
    args = parser.parse_args()
    if args.print != "-" or not args.json:
        parser.error("this fixture requires JSONL output and stdin")

    prompt = sys.stdin.buffer.read().decode("utf-8")
    fixture = Path(__file__).parent
    mode = (fixture / "fixture-mode").read_text().strip()
    if "arquilo.decision_input.v1" in prompt:
        phase = "decision"
        option = "FOUR" if "FOUR" in prompt else "COMPLETE"
        summary = json.dumps({"option": "INVALID" if mode == "wrong-option" else option,
                              "explanation": "Fixture reviewed the evidence."})
    elif "blocking_issues" in prompt and "breakdown_recommended" in prompt:
        phase = "review"
        # Deliberately use the supported legacy response here to exercise Decide dispatch.
        summary = "No issues. I inspected the actual output file and verified all requested acceptance criteria."
    else:
        phase = "production"
        summary = "The fixture completed the requested task."

    sid = "20261206-100000-" + uuid.uuid4().hex[:6]
    home = Path(os.environ.get("FREEHAND_HOME", str(Path.home() / ".freehand")))
    session_path = str(home / "sessions" / sid)
    with (fixture / "calls.jsonl").open("a", encoding="utf-8") as audit:
        audit.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(), "phase": phase,
                                "session": session_path, "prompt": prompt}) + "\n")

    emit("session", schema=1, id=sid, path=session_path, version="0.1.2", resumed=False)
    emit("model_call", turn=1)
    emit("text", delta="Partial stream content, never the final answer")
    if mode == "unexpected-tool":
        emit("tool_start", name="bash", args={"command": "pwd"})
        emit("tool_end", name="bash", result="/work")
    if mode == "malformed":
        print("{", flush=True)
        return 0
    if mode == "missing-result":
        return 0
    if mode == "foreign-session":
        session_path += "-foreign"
    if mode == "blank-answer":
        summary = "   "
    status = mode if mode.startswith("stopped_") else "done"
    if phase == "review" and mode == "review-stops":
        status = "stopped_max_turns"
    emit("result", status=status, summary=summary, session=session_path, model=args.model or "fixture-model",
         usage={"input_tokens": 23, "output_tokens": 5, "model_calls": 1, "tool_calls": 0,
                "cached_tokens": 0, "cache_write_tokens": 0, "cost_usd": 0.0})
    return 17 if mode == "nonzero" else 0


if __name__ == "__main__":
    raise SystemExit(main())
