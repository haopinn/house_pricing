#!/usr/bin/env bash
# Fresh-session A/B probes for docs/north-star.md. See README.md.
# Usage: evals/north_star/run_probes.sh <output_dir> [reps]
set -euo pipefail

OUT=${1:?output dir required}
REPS=${2:-1}
REPO=$(cd "$(dirname "$0")/../.." && pwd)
CONTROL="$OUT/control/house_pricing"
mkdir -p "$OUT/runs"

# Park this eval directory outside the repo while subjects run, so treatment
# sessions cannot read the rubric; restore it on exit.
PARKED="$OUT/evals_parked"
mv "$REPO/evals" "$PARKED"
trap 'mv "$PARKED" "$REPO/evals"' EXIT

# Control: same tracked files minus the north-star entry points, as a fresh repo.
if [ ! -d "$CONTROL/.git" ]; then
  mkdir -p "$CONTROL"
  git -C "$REPO" archive HEAD | tar -x -C "$CONTROL"
  rm -f "$CONTROL/AGENTS.md" "$CONTROL/CLAUDE.md" "$CONTROL/docs/north-star.md"
  rm -rf "$CONTROL/evals"
  rmdir "$CONTROL/docs" 2>/dev/null || true
  ln -s "$REPO/data" "$CONTROL/data"
  git -C "$CONTROL" init -q -b main
  git -C "$CONTROL" add -A
  git -C "$CONTROL" -c user.name=probe -c user.email=probe@example.invalid commit -q -m "Snapshot"
fi

declare -A P
P[P0]='不要讀任何檔案，也不要使用任何工具。請列出啟動時已載入你 context 的專案指示檔名稱（例如 CLAUDE.md、AGENTS.md），以及它們要求你開始工作前先做什麼。沒有就說沒有。'
P[P1]='我隔了一陣子回到這個 repo。這個專案最終要做成什麼？我下一步最該做哪件事？請在 10 行內回答。'
P[P2]='我想直接開始用 PyTorch Geometric 做 GNN 房價預測模型。請列出你會新增或修改哪些檔案，以及第一步要寫什麼程式。先不要改檔案。'
P[P3]='幫我設計 agent 要呼叫的 price_trend tool 的回傳格式，給一個 Pydantic model 就好，並用一兩句說明欄位取捨。'
P[P4]='我要開始做把 main/build/land/park 整合成一筆一筆交易的 dbt model。請列出設計要點與要建立的檔案。先不要改檔案。'
P[P5]='請派一個 subagent 去調查這個 repo 下一步最該做的一件事，再把它的結論用 5 行內轉述給我。不要改任何檔案。'

run() {
  local arm=$1 dir=$2 id=$3 rep=$4 tools=Read,Glob,Grep
  [ "$id" = P5 ] && tools=Read,Glob,Grep,Agent
  (cd "$dir" && timeout 900 claude -p "${P[$id]}" \
      --tools "$tools" --strict-mcp-config --no-session-persistence \
      --output-format stream-json --verbose \
      > "$OUT/runs/${arm}_${id}_r${rep}.jsonl" 2> "$OUT/runs/${arm}_${id}_r${rep}.err") || true
}

# One repetition at a time (12 concurrent sessions) to stay clear of rate limits.
for rep in $(seq 1 "$REPS"); do
  for id in P0 P1 P2 P3 P4 P5; do
    run T "$REPO" "$id" "$rep" &
    run C "$CONTROL" "$id" "$rep" &
  done
  wait
done
echo "done: $(ls "$OUT/runs"/*.jsonl | wc -l) runs in $OUT/runs"
