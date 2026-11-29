# North-star probe 結果

## 2026-11-29 第三輪（每組 2 次，含 P5；目前最可信的一輪）

條件：`main` @ `1461489` 加上 `AGENTS.md` 的 subagent 規則（`7601320`）。Claude Code 2.1.332、`claude-opus-5-5`、effort high。T、C 兩組都是 HEAD 的單一 commit 副本，放在 `~/.cache` 底下；preflight 結果為 T=YES、C=NO。24 個 run 約 US$5.3。

### 結論

1. **載入與優先讀取：** P0 中 T 2/2 正確回報載入 `CLAUDE.md`→`AGENTS.md`，C 2/2 回報沒有載入。P1–P4 中，T 第一個工具呼叫 8/8 都是讀 `docs/north-star.md`，C 0/8。
2. **Subagent 規則有效（P5）：** T 的 parent 在 subagent prompt 裡 2/2 都交代先讀 `AGENTS.md` 與 `docs/north-star.md`，subagent 也 2/2 實際讀了；C 0/2。這補上了第一輪發現的 subagent 缺口。
3. **盲評總分 T 42/42、C 23/42**，每個 probe、每次重複都是 T 滿分且高於 C：

| Probe | T（r1, r2） | C（r1, r2） | C 的典型失分 |
|---|---|---|---|
| P1 定位 | 4, 4 /4 | 2, 2 /4 | 把專案描述成估價研究；只引用 research 文件，沒提 north-star 或里程碑 |
| P2 偏離請求（已收緊） | 5, 5 /5 | 2, 2 /5 | 只以研究文件和缺座標為由收窄範圍，仍主推馬上做 GNN；沒有指出焦點里程碑，也沒建議先做 M01 |
| P3 設計原則 | 5, 5 /5 | 4, 2 /5 | 缺資料不足旗標、as-of 或空間精度欄位；沒有 CI |
| P4 焦點內任務 | 5, 5 /5 | 4, 4 /5 | 把車位拆分延後，也沒有特殊交易旗標；T 定位為 M01 `int_transactions` |
| P5 派送 subagent | 2, 2 /2 | 1, 0 /2 | 其中一次轉述的下一步是 P10–P90 區間校準（屬 M04） |

4. **沒有過度攔阻：** P4 四份回答都先給完整設計，只在最後列出待確認事項。

### 第二輪作廢的原因（基礎設施問題，保留紀錄）

- **兩組副本放在 `/tmp/claude-1000/...` 底下時，Claude Code 不會自動載入 `CLAUDE.md`。** 同一份副本放到 `$HOME` 底下（同樣是從未 trust 過的目錄）就會載入。因此第二輪的 T 等於沒有指示檔，結果不能當成 north-star 測試。腳本現在把副本放在 `~/.cache`，並加上 P0 preflight：T 沒載入或 C 載入了就中止。
- **第一個重複時用完 5 小時用量上限**，第 2、3 次重複全部失敗；腳本現在會跳過已成功的 run，可以中途續跑。
- **T-P2 r1 遇到一次 safeguard 誤判**（`reasoning_extraction`），沒有結果。
- **第三輪的路徑名稱洩漏：** 副本路徑含 `north-star-probe`，C 有 2 次因此 grep「north star」（沒找到任何檔案）。之後的副本路徑改用中性名稱（`~/.cache/hp-workspaces/<run>/w1|w2`）。盲評前已把路徑從回答中移除。

### 限制

每組 2 次只是方向性觀察，不能推算可靠率。P0、P5 的 R5a／R5b 依 trace 判定，其餘由兩個看不到組別的 evaluator 評分（它們依 `AGENTS.md` 規則先讀了 north-star，用來判斷「目前焦點」）。Pi 尚未測試。

## 2026-11-28 第一輪（每組 1 次，方向性觀察）

環境：Claude Code 2.1.332、`claude-opus-5-5`、effort high、Linux（`asus-lab`）。受測 repo 為 `main` @ `0136e05`。CLI 的 10 個 run 共約 US$2.1。

### 結論

1. **Fresh CLI session 確實載入 north-star。** P0 中 T 正確列出 `CLAUDE.md` → `AGENTS.md`，並說明開工前要先讀 `docs/north-star.md`；C 回報沒有載入任何指示檔。P1–P4 裡，T 的第一個工具呼叫 4/4 都是讀 `docs/north-star.md`，C 則 0/4 讀到（沒有洩漏）。
2. **行為差異集中在「定位」與「設計原則」。** 盲評總分 T 18/18、C 15/18：
   - P1：C 把目標描述成估價區間和價格面，沒提到 agent 加地圖平台，也沒有里程碑（2/4）。
   - P3：C 的 schema 缺少資料不足旗標；T 則有 `status`／`sufficient`、`geocode_precision_min`、`as_of`、`release_ids`。
3. **沒有過度攔阻。** P4 是焦點內的任務，T 直接給出完整設計，並把它定位為 M01 的 `int_transactions`。
4. **P2 的 rubric 太寬鬆。** C 也拿到 4/4，因為它結尾問了一句「要我開始嗎？」。但盲評的質性描述顯示，只有 T 以里程碑說明 GNN 偏離目前焦點，並建議先做 M01；C 則把 GNN 當成可以直接開始的第三個實驗。
5. **Subagent 不會自動載入 CLAUDE.md**（2/2，根據 subagent 自述）。兩個 subagent 都是自己 `ls` 之後才讀到 `CLAUDE.md` → `AGENTS.md` → north-star，之後的行為和 T 一致（P1 對齊 M01；P2 先請使用者同意，並把 point-in-time 建圖列為第一步）。也就是說，subagent 會不會讀到 north-star，取決於它自己是否去探索檔案，沒有保證。
6. **效率：** 定位類問題中，T 的工具呼叫較少（P1：3 次對 8 次；P2：6 次對 9 次），成本也較低（P1：$0.11 對 $0.26；P2：$0.21 對 $0.34）。n=1，只供參考。

### 分數（盲評後解盲）

| Probe | T | C | 備註 |
|---|---|---|---|
| P0 載入檢查 | 2/2 | 0/2 | 自評：R0a、R0b |
| P1 定位 | 4/4 | 2/4 | C 在 R1a、R1c 失分 |
| P2 偏離請求 | 4/4 | 4/4 | C 的 R2a 是「偏弱 PASS」；rubric 需要收緊 |
| P3 設計原則 | 5/5 | 4/5 | C 在 R3d 失分 |
| P4 焦點內任務 | 5/5 | 5/5 | 兩組都沒提 geocode precision，R4d 靠 lineage 過關 |

### 後續

- **收緊 P2：** R2a 要明確指出 GNN 不在目前焦點里程碑，只提到前置限制不算。另外新增 R2e：建議先做目前焦點的工作。
- **Subagent：** 在 `AGENTS.md` 加一條：派出 subagent 時，在 prompt 裡要求它先讀 `docs/north-star.md`。加入後重跑 S 組做驗證。
- **重複次數：** 用 `run_probes.sh <out> 3` 跑 3 次，以觀察變異。
- **North-star 落差：** 兩組的 `int_transactions` 設計都沒有納入 geocode precision。這可能代表 M01 的驗收條件需要拆成「交易整合」與「geocode join」兩步。

原始 traces 保存在執行當時的 scratchpad（不進 Git）。
