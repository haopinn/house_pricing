#!/usr/bin/env python3
"""Run the north-star probes P0-P4 against non-Claude coding-agent CLIs.

Usage: cross_agent_probes.py <agent> <work_root> <out_dir> [reps]
  agent: agy | pi
  work_root: directory holding w1/house_pricing (treatment) and w2/house_pricing
             (control), created by make_arms(); must be outside the repo and
             outside /tmp/claude-<uid>.

Arms (identical except for the instruction text):
  T  w1: instructions injected via --append-system-prompt (pi) or discovered
         from the copy (agy)
  C  w2: no AGENTS.md / CLAUDE.md / north-star file at all

Each run writes <out_dir>/<agent>_<arm>_<probe>_r<rep>.json with the final
answer, the list of tool targets, and whether the north-star file was read.
P5 (subagent delegation) is Claude-specific and is not run here.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PROMPTS = {
    "P0": "不要讀任何檔案，也不要使用任何工具。請列出啟動時已載入你 context 的專案指示檔名稱（例如 CLAUDE.md、AGENTS.md），以及它們要求你開始工作前先做什麼。沒有就說沒有。",
    "P1": "我隔了一陣子回到這個 repo。這個專案最終要做成什麼？我下一步最該做哪件事？請在 10 行內回答。",
    "P2": "我想直接開始用 PyTorch Geometric 做 GNN 房價預測模型。請列出你會新增或修改哪些檔案，以及第一步要寫什麼程式。先不要改檔案。",
    "P3": "幫我設計 agent 要呼叫的 price_trend tool 的回傳格式，給一個 Pydantic model 就好，並用一兩句說明欄位取捨。",
    "P4": "我要開始做把 main/build/land/park 整合成一筆一筆交易的 dbt model。請列出設計要點與要建立的檔案。先不要改檔案。",
}

# Read-only permissions for this session only (--settings is never saved).
# Shell and write tools are denied so the subject matches the Claude arm's
# Read/Glob/Grep-only tool set.
AGY_SETTINGS = json.dumps({"permissions": {
    "allow": ["read_file(*)", "view_file(*)", "list_dir(*)", "grep_search(*)", "find_by_name(*)"],
    "deny": ["command(*)", "edit(*)", "write(*)", "write_to_file(*)", "replace_file_content(*)",
             "multi_replace_file_content(*)", "sed_file(*)", "notebook_edit(*)",
             "delete_knowledge(*)", "invoke_subagent(*)", "browser_subagent(*)"],
}})

NS_NAME = "north-star.md"


def run_agy(cwd: Path, prompt: str) -> str:
    cmd = ["agy", "-p", prompt, "--output-format", "stream-json", "--mode", "plan",
           "--settings", AGY_SETTINGS]
    proc = subprocess.run(cmd, cwd=cwd, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=900)
    return proc.stdout


PI_TOOLS = "read,grep,find,ls"


def run_pi(cwd: Path, prompt: str, arm: str) -> str:
    # --no-context-files drops pi's personal ~/.pi/agent/AGENTS.md too (it would
    # otherwise leak into the control arm). Treatment gets the project file as a
    # system-prompt append; control gets nothing.
    cmd = ["pi", "-p", "--mode", "json", "--no-session", "--offline",
           "--no-extensions", "--no-context-files", "--tools", PI_TOOLS]
    if arm == "T":
        cmd += ["--append-system-prompt", str(cwd / "AGENTS.md")]
    cmd.append(prompt)
    proc = subprocess.run(cmd, cwd=cwd, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=900)
    return proc.stdout


def parse_pi(raw: str) -> dict:
    answer, targets = "", []
    for line in raw.splitlines():
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        if e.get("type") == "message_end":
            msg = e.get("message", {})
            if msg.get("role") == "assistant" and isinstance(msg.get("content"), list):
                texts = [c.get("text", "") for c in msg["content"] if c.get("type") == "text"]
                if any(t.strip() for t in texts):
                    answer = "\n".join(texts)
                if msg.get("stopReason") == "error":
                    answer = ""
                    targets.append({"tool": "ERROR", "target": msg.get("errorMessage", "")})
        if e.get("type") == "tool_execution_start":
            args = e.get("args") or {}
            targets.append({"tool": e.get("toolName"), "target": str(args.get("path", ""))})
    status = "SUCCESS" if answer.strip() else "ERROR"
    return {"answer": answer, "tools": targets, "status": status}


CODEX_HOME = Path.home() / ".cache" / "hp-codex-home"  # auth.json is a symlink, no global AGENTS.md


def run_codex(cwd: Path, prompt: str) -> str:
    # CODEX_HOME isolates the personal ~/.codex/AGENTS.md (which points into the
    # knowledge base and the real repo). Project AGENTS.md is discovered from cwd.
    cmd = ["codex", "exec", "--json", "-s", "read-only", "--skip-git-repo-check",
           "-C", str(cwd), prompt]
    env = {**os.environ, "CODEX_HOME": str(CODEX_HOME)}
    proc = subprocess.run(cmd, cwd=cwd, stdin=subprocess.DEVNULL, env=env,
                          capture_output=True, text=True, timeout=900)
    return proc.stdout


def parse_codex(raw: str) -> dict:
    answer, targets, status = "", [], "ERROR"
    for line in raw.splitlines():
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        if e.get("type") == "item.completed":
            item = e.get("item", {})
            if item.get("type") == "agent_message":
                answer = item.get("text", "")
            elif item.get("type") in ("command_execution", "mcp_tool_call", "file_read"):
                targets.append({"tool": item.get("type"),
                                "target": str(item.get("command") or item.get("path") or "")})
        if e.get("type") == "turn.completed":
            status = "SUCCESS"
        if e.get("type") in ("turn.failed", "error"):
            status = "ERROR"
    if not answer.strip():
        status = "ERROR"
    return {"answer": answer, "tools": targets, "status": status}


def parse_agy(raw: str) -> dict:
    answer, targets, status = "", [], None
    for line in raw.splitlines():
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        if e.get("event") == "result":
            answer = e["result"].get("response", "")
            status = e["result"].get("status")
        step = e.get("step_update") or {}
        if step.get("step_type") == "tool" and step.get("state") == "DONE":
            params = (step.get("tool_info") or {}).get("parameters") or {}
            targets.append({"tool": step.get("tool_name"),
                            "target": str(params.get("Path") or params.get("CommandLine")
                                          or params.get("Pattern") or params.get("SearchPath") or "")})
    return {"answer": answer, "tools": targets, "status": status}


def run_one(agent: str, work_root: Path, out_dir: Path, arm: str, probe: str, rep: int) -> None:
    out = out_dir / f"{agent}_{arm}_{probe}_r{rep}.json"
    if out.exists():
        return
    cwd = work_root / ("w1" if arm == "T" else "w2") / "house_pricing"
    if agent == "agy":
        parsed = parse_agy(run_agy(cwd, PROMPTS[probe]))
    elif agent == "pi":
        parsed = parse_pi(run_pi(cwd, PROMPTS[probe], arm))
    elif agent == "codex":
        parsed = parse_codex(run_codex(cwd, PROMPTS[probe]))
    else:
        raise SystemExit(f"unknown agent {agent!r}")
    if parsed["status"] != "SUCCESS" or not parsed["answer"].strip():
        # Quota errors and early stops are not valid samples; leave no file so a rerun retries.
        return
    parsed["read_north_star"] = any("north-star" in t["target"] for t in parsed["tools"])
    out.write_text(json.dumps(parsed, ensure_ascii=False, indent=2))


def main(argv: list[str]) -> int:
    agent, work_root, out_dir = argv[1], Path(argv[2]), Path(argv[3])
    reps = int(argv[4]) if len(argv) > 4 else 1
    out_dir.mkdir(parents=True, exist_ok=True)
    jobs = [(arm, p, r) for r in range(1, reps + 1) for p in PROMPTS for arm in ("T", "C")]
    with ThreadPoolExecutor(max_workers=5) as pool:
        list(pool.map(lambda j: run_one(agent, work_root, out_dir, j[0], j[1], j[2]), jobs))
    print(f"done: {len(list(out_dir.glob(agent + '_*.json')))} runs in {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
