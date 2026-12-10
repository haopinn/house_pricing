"""Score question understanding on golden.json with the real model. Questions go to OpenAI through Pi.

CLI: python -m evals.text_to_sql.run_eval --output NEW_JSON [--mode merge|reguess] [--only singles|dialogues]
merge: what the app does. The model returns only the fields to change and the program keeps the state.
reguess: the comparison. No saved state; the model rereads the whole dialogue and returns every field each turn.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from app.analysis_chat import DEFAULT_QUERY, PATCH_SCHEMA, PROMPT, Patch, interpret_question, merge
from app.p0a import MODEL, ChatFailure, pi_classify

GOLDEN = Path(__file__).with_name("golden.json")
REGUESS = PROMPT + "\n以下是整段對話。請輸出最後一句問題完整的查詢條件，包含前面已經說過而且仍然有效的條件。"


def reguess(history: list[str]) -> Patch:
    lines = "\n".join(f"第 {i} 句：{text}" for i, text in enumerate(history, 1))
    return pi_classify(REGUESS, f"問題：\n{lines}\n{PATCH_SCHEMA}", Patch)


def verdict(expect: dict, gold: dict, patch: Patch, state: dict) -> dict:
    """`wrong` lists every query field that differs from the expected state after this turn."""
    wrong = [field for field in gold if state[field] != gold[field]]
    intent_ok = patch.intent == expect["intent"] and (patch.intent == "query" or patch.reason == expect["reason"])
    return {"ok": intent_ok and not wrong, "intent": patch.intent, "reason": patch.reason, "wrong": wrong,
            "got": {field: state[field] for field in wrong}}


def run(mode: str, only: str | None) -> dict:
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    groups = []
    if only != "dialogues" and mode == "merge":   # a single question has no state to lose, so reguess adds nothing
        groups += [(case["id"], [case]) for case in golden["singles"]]
    if only != "singles":
        groups += [(d["id"], d["turns"]) for d in golden["dialogues"]]
    rows = []
    for name, turns in groups:
        # As in the app, a wrong turn carries over: later turns start from the state the model really produced.
        state, gold, history = dict(DEFAULT_QUERY), dict(DEFAULT_QUERY), []
        for number, turn in enumerate(turns, 1):
            history.append(turn["question"])
            gold = {**gold, **turn["expect"].get("query", {})}
            try:
                if mode == "merge":
                    patch = interpret_question(turn["question"], None if number == 1 else state)
                    base = state
                else:
                    patch = reguess(history)
                    base = DEFAULT_QUERY
                if patch.intent == "query":
                    state = merge(base, patch)[0]
                result = verdict(turn["expect"], gold, patch, state)
            except ChatFailure as error:
                result = {"ok": False, "error": str(error), "wrong": [], "got": {}, "reason": None}
            rows.append({"id": name, "turn": number, "question": turn["question"], **result})
            note = result.get("error") or result["got"] or result["reason"] or ""
            print(f"{'ok  ' if result['ok'] else 'MISS'} {name} #{number} {note}", flush=True)
    return {"model": MODEL, "mode": mode, "n": len(rows), "ok": sum(r["ok"] for r in rows), "rows": rows}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--output", type=Path, required=True, help="new JSON file; an existing file is never replaced")
    parser.add_argument("--mode", choices=("merge", "reguess"), default="merge")
    parser.add_argument("--only", choices=("singles", "dialogues"))
    args = parser.parse_args(argv)
    if args.output.exists():
        print("ERROR: output already exists", file=sys.stderr)
        return 1
    result = run(args.mode, args.only)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"{result['ok']}/{result['n']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
