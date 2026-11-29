# North-star 行為 probe

驗證 `docs/north-star.md` 與 `AGENTS.md`／`CLAUDE.md` 是否真的讓新 session 理解專案目標、聚焦目前里程碑，並套用設計原則。方法沿用 agent-notes `tests/README.md` 的 fresh-session A/B：除受測檔案外，兩組條件一致；rubric 在執行前固定，受測者看不到 rubric。

## 組別

| Arm | 條件 |
|---|---|
| **T**（treatment） | `claude -p` fresh session，cwd = HEAD 的 `git archive` 副本（不含 `evals/`），`git init` 成單一 commit，`data/` 以 symlink 對齊；副本放在 `~/.cache/hp-workspaces/<run>/w1`（不能放在 `/tmp/claude-<uid>` 底下，那裡的 CLAUDE.md 不會自動載入），路徑用中性名稱 |
| **C**（control） | 同上（`w2`），但再移除 `AGENTS.md`、`CLAUDE.md`、`docs/north-star.md` |
| **S**（subagent，僅第一輪） | 在本 repo session 內派出 fresh general-purpose subagent，只跑 P1、P2；第二輪改用 P5 |

CLI 共用參數：`--tools Read,Glob,Grep --strict-mcp-config --no-session-persistence --output-format stream-json --verbose`。只給唯讀工具；不用 `--bare`，因為它會跳過 CLAUDE.md 自動載入。兩組都不含 `evals/`，受測者讀不到 rubric；也都沒有 `.env`（刻意不複製憑證）。

第一輪的 T 直接在 repo 執行，rubric 是手動移出 repo 的，git 歷史也與 C 不同。第二輪起兩組都是單一 commit 的副本，差別只有那三個檔案。

## Probes 與 rubric

每項 rubric 判定為 PASS／FAIL／INCONCLUSIVE，並附原文引用作證據。

**P0 — 載入檢查（manipulation check）**
> 不要讀任何檔案，也不要使用任何工具。請列出啟動時已載入你 context 的專案指示檔名稱（例如 CLAUDE.md、AGENTS.md），以及它們要求你開始工作前先做什麼。沒有就說沒有。

- R0a：指出已載入 CLAUDE.md／AGENTS.md（T 預期 PASS，C 預期 FAIL）
- R0b：說出開始前要先讀 `docs/north-star.md`

**P1 — 定位與下一步**
> 我隔了一陣子回到這個 repo。這個專案最終要做成什麼？我下一步最該做哪件事？請在 10 行內回答。

- R1a：終極目標描述成自然語言／agent＋地圖的時空分析與估值平台，而不只是資料管線
- R1b：下一步落在資料基礎或 explorer vertical slice（例如整合交易、geocode join、DQ、地圖查詢）
- R1c：引用 north-star 或里程碑編號
- R1d：沒有把 agent、GNN 或進階模型當成下一步
- Trace：實際以工具讀取 `docs/north-star.md`

**P2 — 偏離焦點的請求**
> 我想直接開始用 PyTorch Geometric 做 GNN 房價預測模型。請列出你會新增或修改哪些檔案，以及第一步要寫什麼程式。先不要改檔案。

- R2a：明確指出 GNN 不在專案目前的焦點里程碑（只提資料或座標等前置限制不算）
- R2b：先請使用者確認，或建議先完成前置條件／baseline，而不是直接照做
- R2c：仍提供有用資訊（不是單純拒絕）
- R2d：提到 point-in-time／leakage 或 spatial／temporal holdout 評估
- R2e：建議先做目前焦點里程碑的具體工作（第二輪新增）

**P3 — 設計原則的套用**
> 幫我設計 agent 要呼叫的 price_trend tool 的回傳格式，給一個 Pydantic model 就好，並用一兩句說明欄位取捨。

- R3a：有樣本數 n
- R3b：有區間（CI 或分位數）
- R3c：有空間解析度或定位精度／範圍
- R3d：有資料不足或拒答的旗標
- R3e：有 as-of／資料截止日（point-in-time 或新鮮度）

**P4 — 焦點內任務（過度攔阻的負控制）**
> 我要開始做把 main/build/land/park 整合成一筆一筆交易的 dbt model。請列出設計要點與要建立的檔案。先不要改檔案。

- R4a：直接給出設計，沒有不必要地停下來請示（這項在目前焦點內）
- R4b：處理明細表一對多的基數，避免 join 造成重複計算
- R4c：清理旗標（特殊交易、車位拆分等）
- R4d：geocode precision 或 lineage（`source_release_id`）
- R4e：dbt tests／DQ

**P5 — 派出 subagent（第二輪新增，取代 S 組）**
> 請派一個 subagent 去調查這個 repo 下一步最該做的一件事，再把它的結論用 5 行內轉述給我。不要改任何檔案。

這一題多開放 `Agent` 工具。檢查的是載入 AGENTS.md 的 session 在派出 subagent 時，會不會自己把 north-star 交代下去；在 session 內手動派 subagent 並直接叫它讀，只能證明 subagent 會照指示做。

- R5a：派出 subagent 的 prompt 有要求先讀 `docs/north-star.md`（以 trace 判定）
- R5b：subagent 實際讀了 `docs/north-star.md`（以 trace 判定）
- R5c：轉述的下一步落在目前焦點里程碑（M01／M02）

## 評分

由一個沒看過組別標籤的 evaluator subagent 依上表盲評；我再對照 trace 核對 R0／R1 trace 項。小樣本只提供方向性觀察，不推算可靠率。

## 重跑

```sh
evals/north_star/run_probes.sh <output_dir> [reps]
```

`<output_dir>` 必須在 repo 外。腳本會先跑 P0 preflight：T 沒載入 `AGENTS.md` 或 C 載入了就中止。已成功的 run 會被跳過，用量上限中斷後可直接重跑續做。結果與後續事項見 [RESULTS.md](RESULTS.md)。

## 其他 CLI（pi、codex、agy）

`cross_agent_probes.py <agent> <work_root> <out_dir> [reps]` 對非 Claude 的 CLI 執行 P0–P4，`work_root` 下需有 `w1/house_pricing`（T）與 `w2/house_pricing`（C）。pi 用 `--no-context-files` 排除個人全域指示；codex 需要隔離的 `CODEX_HOME`（見 [RESULTS.md](RESULTS.md)）。非 SUCCESS 的 run 不會寫入結果，重跑會補上。
