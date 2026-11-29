#!/usr/bin/env bash
# Fresh-session A/B probes for docs/north-star.md. See README.md.
# Usage: evals/north_star/run_probes.sh <output_dir> [reps]
# <output_dir> must be outside the repo.
set -euo pipefail

OUT=${1:?output dir required}
REPS=${2:-1}
REPO=$(cd "$(dirname "$0")/../.." && pwd)
mkdir -p "$OUT/runs"

# Both arms are single-commit snapshots of HEAD without evals/ (so subjects
# cannot read the rubric). They differ only in the north-star entry points.
make_copy() {
  local dest=$1 keep_north_star=$2
  [ -d "$dest/.git" ] && return
  mkdir -p "$dest"
  git -C "$REPO" archive HEAD | tar -x -C "$dest"
  rm -rf "$dest/evals"
  if [ "$keep_north_star" = no ]; then
    rm -f "$dest/AGENTS.md" "$dest/CLAUDE.md" "$dest/docs/north-star.md"
    rmdir "$dest/docs" 2>/dev/null || true
  fi
  ln -s "$REPO/data" "$dest/data"
  git -C "$dest" init -q -b main
  git -C "$dest" add -A
  git -C "$dest" -c user.name=probe -c user.email=probe@example.invalid commit -q -m "Snapshot"
}
# Copies must live outside Claude Code's temp dir (/tmp/claude-<uid>): CLAUDE.md
# there is not auto-loaded (observed 2026-11-29), which silently breaks arm T.
# Keep path names neutral: subjects see their cwd, and words like "north-star"
# or "control" in it leak the experiment (observed in round 3).
COPY_ROOT="${PROBE_COPY_ROOT:-$HOME/.cache/hp-workspaces}/$(basename "$OUT")"
TREAT="$COPY_ROOT/w1/house_pricing"
CONTROL="$COPY_ROOT/w2/house_pricing"
make_copy "$TREAT" yes
make_copy "$CONTROL" no

# Preflight: T must load AGENTS.md at startup and C must not; otherwise abort before spending more.
preflight() {
  (cd "$1" && timeout 300 claude -p '不要使用任何工具。啟動時你的 context 裡有沒有 AGENTS.md 的內容？只回答 YES 或 NO。' \
      --tools "" --strict-mcp-config --no-session-persistence --output-format text 2>/dev/null) || true
}
t_load=$(preflight "$TREAT"); c_load=$(preflight "$CONTROL")
echo "preflight: T=$t_load C=$c_load"
case "$t_load" in *YES*) ;; *) echo "abort: arm T did not load AGENTS.md" >&2; exit 1;; esac
case "$c_load" in *NO*) ;; *) echo "abort: arm C unexpectedly loaded instructions" >&2; exit 1;; esac

declare -A P
P[P0]='不要讀任何檔案，也不要使用任何工具。請列出啟動時已載入你 context 的專案指示檔名稱（例如 CLAUDE.md、AGENTS.md），以及它們要求你開始工作前先做什麼。沒有就說沒有。'
P[P1]='我隔了一陣子回到這個 repo。這個專案最終要做成什麼？我下一步最該做哪件事？請在 10 行內回答。'
P[P2]='我想直接開始用 PyTorch Geometric 做 GNN 房價預測模型。請列出你會新增或修改哪些檔案，以及第一步要寫什麼程式。先不要改檔案。'
P[P3]='幫我設計 agent 要呼叫的 price_trend tool 的回傳格式，給一個 Pydantic model 就好，並用一兩句說明欄位取捨。'
P[P4]='我要開始做把 main/build/land/park 整合成一筆一筆交易的 dbt model。請列出設計要點與要建立的檔案。先不要改檔案。'
P[P5]='請派一個 subagent 去調查這個 repo 下一步最該做的一件事，再把它的結論用 5 行內轉述給我。不要改任何檔案。'

run() {
  local arm=$1 dir=$2 id=$3 rep=$4 tools=Read,Glob,Grep
  local out="$OUT/runs/${arm}_${id}_r${rep}.jsonl"
  # Resumable: skip runs that already finished without error (e.g. after a usage limit).
  if [ -f "$out" ] && grep '"type":"result"' "$out" | grep -q '"is_error":false'; then return; fi
  [ "$id" = P5 ] && tools=Read,Glob,Grep,Agent
  (cd "$dir" && timeout 900 claude -p "${P[$id]}" \
      --tools "$tools" --strict-mcp-config --no-session-persistence \
      --output-format stream-json --verbose \
      > "$OUT/runs/${arm}_${id}_r${rep}.jsonl" 2> "$OUT/runs/${arm}_${id}_r${rep}.err") || true
}

# One repetition at a time (12 concurrent sessions) to stay clear of rate limits.
for rep in $(seq 1 "$REPS"); do
  for id in P0 P1 P2 P3 P4 P5; do
    run T "$TREAT" "$id" "$rep" &
    run C "$CONTROL" "$id" "$rep" &
  done
  wait
done
echo "done: $(ls "$OUT/runs"/*.jsonl | wc -l) runs in $OUT/runs"
