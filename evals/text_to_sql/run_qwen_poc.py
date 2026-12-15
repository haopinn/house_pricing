"""Run the P0b golden questions against the existing loopback qwen35-server."""
from __future__ import annotations

import argparse
import io
import json
import time
from contextlib import redirect_stdout
from pathlib import Path
from statistics import median, quantiles
from unittest.mock import patch

from app.qwen import MODEL, interpret_local, qwen_classify
from evals.text_to_sql import run_eval


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--guarded", action="store_true", help="use the same interpreter as P0b --local-qwen")
    parser.add_argument("--golden", type=Path, default=run_eval.GOLDEN)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("output already exists")
    elapsed_ms = []

    interpret = interpret_local if args.guarded else run_eval.interpret_question

    def timed_interpret(question, query):
        start = time.monotonic()
        try:
            return interpret(question, query)
        finally:
            elapsed_ms.append(round(1000 * (time.monotonic() - start)))

    with (patch("app.analysis_chat.pi_classify", qwen_classify),
          patch.object(run_eval, "interpret_question", timed_interpret),
          patch.object(run_eval, "GOLDEN", args.golden), redirect_stdout(io.StringIO())):
        result = run_eval.run("merge", None)
    result["model"] = MODEL
    result["guarded"] = args.guarded
    for row, elapsed in zip(result["rows"], elapsed_ms, strict=True):
        del row["question"], row["got"]
        row["elapsed_ms"] = elapsed
    with args.output.open("x", encoding="utf-8") as output:
        json.dump(result, output, ensure_ascii=False, indent=2)
        output.write("\n")
    successful_ms = [r["elapsed_ms"] for r in result["rows"] if "error" not in r]
    print(f'{result["ok"]}/{result["n"]} exact, {len(successful_ms)}/{result["n"]} valid')
    if len(successful_ms) >= 2:
        print(f"p50 {median(successful_ms):.0f} ms, p95 {quantiles(successful_ms, n=20, method='inclusive')[18]:.0f} ms")


if __name__ == "__main__":
    main()
