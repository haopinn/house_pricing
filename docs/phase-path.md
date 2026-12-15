# Phase Path：成交地圖 → 空間聯動 → 視覺化擴充

[North Star](north-star.md) 定義長期契約；本頁記錄 M01 → M02 的實作順序與驗收。這是計畫，不代表功能已完成。LangGraph 先納入一條可驗收的查詢路徑，不等於提前展開完整 M05。

## P0a-data：資料層 walking skeleton（② → ③ → ⑥ 的前置）

先釘選一個 `112S1` release 與同一 SQLite 讀取交易的 geocode 快照，以來源鍵保留未定位成交，輸出中山區 2022 年已定位成交的季度申報單價中位數、`n`、有效單價成交的行政區定位覆蓋率與快照識別（分母先排除無效單價，另報過濾前筆數）。完整範圍、重跑方式及限制見 [P0a 資料層](p0a-data.md)。合成測試與獨立聚合需核對 join 不增列、過濾、單位、中位數、覆蓋率和空結果；快照不得覆寫。此階段完成不等於下方完整 P0a 完成。

## P0a：Walking skeleton（② → ③ → ⑥ → ⑦ → ⑧）

- **固定範圍：** 讀取已匯入的 2022–2026 年台北市中山區房地成交。每次開頁或問答，服務從同一個 SQLite 唯讀交易讀取已提交的定位結果。保留未定位列作覆蓋率分母。只有 `address / matched` 且單價有效的成交進地圖和季度價格表。見 [P0a 資料層](p0a-data.md)。
- FastAPI、Jinja2 與 MapLibre 提供本機地圖。浮動面板顯示定位覆蓋率、各年同季合併的中位數、`n` 與固定問答。HTML 報表於 2026-12-03 移除。啟動與 SSH 轉發見 [P0a 服務](p0a-view.md)。
- **兩個固定問題：** 同一進程執行 LangGraph，由 Pi CLI 透過 `openai-codex` 登入呼叫 `gpt-6-luna` 判讀覆蓋率或 Q4 中位數，再讀同一快照。只外送固定問題、指令和分類 schema。不開放自由輸入，不支援其他地區、估價或任意 SQL。

**2026-12-03 驗收（歷史，啟動快照版本；HTML 下載與快照服務已於同日移除）：** 私人服務以 6,924 筆有效單價成交為分母，顯示 572 筆門牌定位成交。Chromium 驗證桌面及手機滿版、數字群聚、點群放大、圖層切換與 HTML 下載。Q4 實際問答與摘要表一致，並回傳匯出報表的快照識別。

**原始單一批次驗收：** 同一 pin 重跑一致，join 不增列；DuckDB 與獨立 Polars 的四季結果一致。瀏覽器已核對 347 個地圖 feature、覆蓋率 347/350 和 Q4 的 n=332／199,378.5 元/m²。所有點落在中山區附近的粗略外框，未逐筆核對門牌精度。下載 HTML 以瀏覽器離線模式開啟，未發網路請求。r4 只開放兩題；其他問題 ID 會被拒絕，不開放自由輸入。兩題已在臨時 loopback 服務經瀏覽器、LangGraph 與 Pi GPT-6 Luna 通過，回傳同一快照 ID。尚未確認使用者裝置的 SSH 轉發。

## P0b：村里年度成交探索（④、⑥–⑧）

第一個空間單位採 NLSC `2026-08-17` 版村里界。村里摘要使用唯一落入一個具名村里的已定位成交（`status = assigned`）。村里圖形排除宜蘭縣龜山島（頭城鎮龜山里保留本島部分）。[村里界研究](../research/nlsc-village-boundaries.md)

- **離線建置（保留）：** `scripts/p0b_data.py build` 讀取已釘選的 LVR release 與 MOA 定位狀態，輸出新目錄 `transactions.parquet`、`villages.parquet`、`manifest.json`（含兩檔與界線、release 的 SHA-256）。既有目錄不覆寫；界線 hash 不符即失敗。
- **服務（2026-12-03 起）：** `uv run --locked --extra p0b python -m app.p0b [--port 8000]` 綁 `127.0.0.1`，啟動時驗證 NLSC 界線並準備幾何。每次開頁、清除選取、選里或問答都從 MOA SQLite 讀取一次已提交的定位結果。`/api/overview`（開頁、清除選取）讀全部定位，提供全台已定位點；`/api/scope` 與問答只讀所選村里外框（外擴約 100 m）內的定位，再依村里代碼精確過濾。`revision` 按查詢範圍計，選里期間地圖點可能比面板舊。`/api/villages` 依視窗載入村里多邊形（zoom ≥ 11）；`/api/scope` 與問答回傳同一套村里年度表（2022–2026；n=0 無已定位成交，n 1–4 樣本不足，n ≥ 5 才給中位數）。
- **前端：** 全臺滿版地圖與群聚。選里後顯示逐年摘要（中位數以萬元/坪顯示，1 坪 = 400/121 m²）與兩題固定問答，HTML 報表已於 2026-12-03 移除；地圖只高亮所選村里，全臺成交點與群聚保持顯示。同名村里以代碼區分。清除選取會回到全臺地圖。滑過成交點顯示該位置的摘要，點一下顯示全部成交明細（含門牌，僅限私人 loopback 服務，`/api/deals`）。
- **2026-12-03 驗收（歷史，快照服務與 HTML 下載版本）：** 16 個批次重算得 441,615 筆成交、7,610 個可選村里，其中 22,772 筆成交唯一落里。Chromium 驗證桌面、手機、選里、清除、舊問答回應防護與 HTML 下載。合成測試核對 0／9／10 筆門檻、10 筆的中位數 550、同名村里、過期快照及匯出一致性。
- **2026-12-03 選里效能驗收：** 用同一份正式資料副本各測 10 次，舊版中位數 2.65 秒，新版 0.64 秒。23,275 個成交點與抽查的 10 個村里摘要一致。正式 8000 的 10 次選里中位數為 0.52 秒。MOA 已回填 43,754 個門牌，重啟後首批 11 個新定位均帶同次交易的落里結果。
- **2026-12-03 即時版驗收：** 8000 的 P0b 在同一程序內從 23,196 增至 23,198 筆唯一落里的已定位成交（16 個 LVR 批次，2022–2026 年）。Chromium 核對選里、實際 Pi 回答與年度筆數，並確認舊報表路由回 404。兩個服務也以合成資料驗證第五筆定位提交後的地圖與摘要更新。
- **2026-12-03 村里範圍讀取驗收（正式 MOA 狀態的私有副本，16 個 LVR 批次，約 5.1 萬列已定位連結）：** 3,969 個有成交的村里，村里讀取與全量讀取的年度 n、中位數、筆數 0 不一致，加總 23,643 筆與全量相同。村里一次讀取加彙總中位數 22 ms、p95 27 ms、最大 120 ms。全量讀取中位數（5 次）由 467 ms 降為 316 ms。新 index 建立 0.10 s、約 4.9 MB；回填每批 2,000 筆中位數 2.5 ms。Chromium 以本機 stub 分類器核對選里、問答、清除後重讀全臺點；實際 Pi 問答因 Codex 用量上限未通過驗收。正式環境套用後，8000 的 `/api/scope`（固定 10 村、3 輪共 30 次）中位數由 525 ms 降為 25 ms，最大由 974 ms 降為 32 ms，各村已定位筆數沒有少於套用前。

### P0b 落釘調查（③–⑥、⑧）

私有地圖可放置或拖曳圖釘。`/api/pin-investigation` 查詢雙北 1 公里內近五年的住宅大樓與華廈。成屋每次查詢以一次唯讀 SQLite 交易取得附近已提交的 MOA 點位，再關聯既有成交 Parquet。地圖彙總點、季度中位數及 95% 信賴區間共用同一查詢結果。預售價格沿用本機 ZIP，點位取自當次讀取的官方 CSV。服務啟動可選用經核准的模型參數。

訓練資料包供離線重現與回測。重跑同一版資料時可傳入原資料包及新模型檔名。使用更新資料時先建置新包，再指定新模型檔。回測通過的鎖版參數可用 `--pin-model` 載入，呈現經校準的 80% 單戶預測區間。

```sh
uv run --locked --extra p0b python -m scripts.pin_valuation_data build --output data/pin-valuation-next
uv run --locked --extra p0b --with 'scikit-learn==1.9.1' python -m scripts.pin_valuation_model --data data/pin-valuation-next --output data/pin-valuation-next/model.json
uv run --locked --extra p0b python -m app.p0b --pin-model data/pin-valuation-next/model.json
```

#### 本機 MLflow 登錄與監測（M04 紀錄）

使用 `--extra mlflow`（MLflow 與 scikit-learn）。追蹤與登錄存於 `data/mlflow/mlflow.db`，成品存於 `data/mlflow/artifacts`，與 MOA SQLite 分開。每個市場各一個 run，記錄資料 SHA-256、git commit、參數、診斷、holdout MAE、列數、覆蓋率與方差參數；失敗或不可用的建置也會留下 run（`--no-mlflow` 可略過）。只有 `published` 的模型會註冊為 `pin-valuation-resale` 或 `pin-valuation-presale`，成品是結構化 JSON，不使用 pickle。

```sh
# train: one run per market; the JSON output is unchanged
uv run --locked --extra p0b --extra mlflow python -m scripts.pin_valuation_model --data data/pin-valuation-next --output data/pin-valuation-next/model.json
# UI (loopback only): serve the champion of each market; a market without one abstains
uv run --locked --extra p0b --extra mlflow python -m app.p0b --pin-registry
# promote a qualified version to champion (rejects absent, unqualified or altered artifacts)
uv run --locked --extra mlflow python -m scripts.pin_mlflow promote --market resale --version 3
uv run --locked --extra mlflow python -m scripts.pin_mlflow status
# rollback: restore the champion recorded in previous_champion
uv run --locked --extra mlflow python -m scripts.pin_mlflow rollback --market resale
# manual monitoring sync: logs completed days only; re-running logs nothing new
uv run --locked --extra mlflow python -m scripts.pin_mlflow monitor-sync
# MLflow UI, loopback only, run in the foreground and stop with Ctrl-C
uv run --locked --extra mlflow mlflow ui --backend-store-uri sqlite:///$PWD/data/mlflow/mlflow.db --host 127.0.0.1 --port 5000
```

`--pin-registry` 與 `--pin-model` 互斥。監測只存當日每市場、模型版本、狀態的筆數、區間寬度總和與耗時總和，不含座標、識別碼或數值。這些數字只描述服務流量，不是實際準確度；實際準確度要等成交實際價格揭露後另行評估。

取得可使用的官方含座標批次後，將點位標準化為 UTF-8 CSV。啟動服務和建置訓練資料包時皆可指定 `--presale-points`。欄位依序為 `county,record_id,trade_date,longitude,latitude,known_on,project_key`。座標採 WGS84，日期採 `YYYY-MM-DD`，`known_on` 為可驗證的點位可見日。同一建案沿用同一組 `project_key`。按縣市、案件編號和成交日精確配對。交易可見日以原始批次下載日保守認定。

### P0b 落釘多輪問答

啟用[本機 Qwen PoC](../research/local_qwen_pin_poc.md)時，先執行 `qwen35-server`，再在 P0b 啟動指令加入 `--local-qwen`。落釘問答只呼叫本機服務，村里固定問題依按鈕 ID 處理。服務無法連線會回報失敗。

LangGraph 的 `interpret` 節點經 pydantic-ai 呼叫模型（`app/llm.py` 的 `classify`）。本機 Qwen 走 OpenAI 相容介面，Luna 由 `PiModel` 包住 Pi CLI。回覆不符 schema 時重試一次。本機 Qwen 的回覆若經原句校驗後會改變合併條件，會附上應改的欄位再問一次，之後仍套用同一套校驗。

每輪問答（含失敗）寫入 `data/p0b/chat_traces.sqlite` 的 `turns` 表，包括問題原文、圖釘座標、模型的全部請求與回覆（含重試）、各節點耗時、合併前後條件與 SQL 參數。公開實例也記錄，頁面會告知。檔案只在本機（0600、不進 Git），不自動刪除。服務日誌仍不記問題與座標。查詢範例：`sqlite3 data/p0b/chat_traces.sqlite "SELECT at, status, question FROM turns ORDER BY id DESC LIMIT 20"`。

落釘後可用自然語言連續追問臺灣本島的成屋成交（2026-12-10 起由雙北開放到本島 19 縣市）。模型（預設 Pi，`gpt-6-luna`）每輪只回傳要改的條件，程式合併到 LangGraph 保存的狀態，再執行參數化 DuckDB SQL。座標只來自頁面。對話存在記憶體，服務重啟即清空。落釘面板自 2026-12-10 起移除查詢表單，一落釘就顯示 1 公里內自 2017 年起的年度平均單價圖（公寓、華廈、住宅大樓，與問答同一份資料，`/api/pin-overview`）。成屋畫實線，官方預售屋簽約紀錄畫虛線，分市場按年計算平均。年份只顯示年，兩個市場各標最新採計月份。缺值斷線。成屋的 95% 信賴區間以成交位置為單位重抽樣。`/api/pin-investigation` 保留。

```sh
# 訓練可解釋回歸（既有檔案不覆寫）
uv run --locked --extra p0b --extra mlflow python -m scripts.hedonic_model --output data/hedonic/model.json
# 訓練單一模型（成屋、預售、租金，需先通過 verify；見 research/single_model.md）
uv run --locked --extra p0b --extra mlflow python -m scripts.tree_model verify --output data/hedonic/VERIFICATION.json
uv run --locked --extra p0b --extra mlflow python -m scripts.tree_model publish --verification data/hedonic/VERIFICATION.json --output data/hedonic/SINGLE.json
# 啟動；不給 --hedonic 時，估價只列相似成交。回歸與樹模型的 JSON 都可以
uv run --locked --extra p0b --extra mlflow python -m app.p0b --hedonic data/hedonic/single-2026-12-14.json
# 用真實模型評測題庫（問題會送到 OpenAI）
uv run --locked --extra p0b python -m evals.text_to_sql.run_eval --output NEW.json
```

- **分析：** 概況、走勢、屋型價差、總價分布、預算涵蓋、與行政區比較、屋齡與單價、新成屋影響、合理價估算。另可問整戶租金概況與合理租金（不含社會住宅、分租和含車位的租約），或查「歷年已申報住宅租約走勢」。已申報住宅租約的口徑涵蓋不同出租型態。預售可查簽約單價走勢，也可問行政區水準的合理價。租金與房價走勢比較、預測與圖釘以外的地點會拒答。
- **範圍：** 附近是圖釘 1 公里（或 500 公尺）內有座標的成交，行政區是圖釘所在區的全部成交，兩者並列。`n<5` 不給中位數，`n<20` 標樣本不足。座標補齊進度因年份而異，附近筆數不稱為成交量。
- **Analysis Evidence：** 每個答案可展開 SQL 與參數、空間範圍、資料來源、套用條件（本輪修改／指定／沿用／預設）、樣本數、資料新鮮度、模型版本與執行軌跡。 定位覆蓋率及其分子只供維運。問答日誌記錄行政區樣本數和覆蓋率，回答、證據面板及 API 回應省略該指標及其分子。
- **歷史季包：** 2017–2022 使用 `scripts.backfill_lvr_sales --start 106S1 --end 111S4 --main-only` 補齊買賣主表，原始 ZIP 保留。再用 `scripts.prepare_lvr_history` 產生 P0b 三市場清單，啟動時傳入 `--history data/parquet/moi_lvr/p0b_history.json`。清單、原始 ZIP 與 Parquet 留在本機。舊租賃缺少出租型態時只進入已申報住宅租約趨勢。歷史定位只讀已存在且經現行界線核對的門牌點。
- **評測：** 見 [題庫結果](../evals/text_to_sql/RESULTS.md)。

### P0b 落釘問答圖表（M02，⑥–⑧）

落釘問答解析器將問題解析為 `Patch.chart`，LangGraph 合併對話條件並執行 `create_chart`。模型只提供結構化參數。後端驗證欄位、單位與資料層級，再以參數化 DuckDB 查詢產生圖、表和回答。伺服器只在問答日誌記錄圖表內容摘要 `chart_revision`、對話識別碼雜湊、輪次、圖種和範圍，省略問題原文、座標與回應。摘要無法單獨還原歷史快照。村里查詢維持原有功能。

| 圖形 | 提問範例 | 解讀 |
|---|---|---|
| 折線 | 畫這附近近五年的單價走勢。改成每季，與所在行政區比較。 | 預設期間從 2017 年起，按年。期間在 36 個月以內，或使用者指定每季時，才按季。直接聚合期內成交，標出查詢窗口未涵蓋的完整期間。缺值斷線。 |
| 長條 | 畫各屋型平均坪數的長條圖。 | 依類別或時間統計筆數、平均、中位數、P25 或 P75。附近與行政區比較只用有座標的成交，兩組可能重疊。 |
| 直方 | 畫總價直方圖，每 500 萬一組。改成占比。 | 左閉右開，最多 200 組。公式與租金須指定組距。 |
| 散點 | 用坪數和總價畫散點圖，依屋型分色。把 Y 軸換成總價除以坪數。 | 單筆成交依固定雜湊最多取 300 點，另列有效總筆數。 |

欄位限同一層級。單筆可使用屋齡、坪數、房數、總價與單價，租賃換成每月租金。公式允許數字、欄位、括號與四則運算，最多 80 字元、40 個符號、4 層括號。加減須同單位。常數不代表換算單位。分母為零時排除該筆並顯示缺值數。無效請求不畫圖，保留先前有效條件。

**圖釘周圍的散點圖**可問「畫這附近各小區域的年化漲幅和毛租金報酬率」。四種自訂圖預設看圖釘 1 公里，也可追問「縮小到 500 公尺」。單筆成交散點一筆一點。使用年化漲幅、毛租金報酬率或期末每坪月租時，先篩選圓內已定位的成交和租約，再以 EPSG:3826 固定的 500 公尺方格分組。方位相對於圖釘所在格，方格可能跨行政區，並非建案或社區界線。沒有合格方格時列出有資料但未納入的原因，保留圖釘範圍。

**跨區散點圖**可問「畫本縣市和相鄰縣市各行政區的房價年化漲幅與毛租金報酬率，依縣市分色」，再追問「擴大到全臺本島」。可選所在縣市、所在及相鄰縣市（共用一段邊界，僅點接觸不算）、本島 19 縣市。新竹市和嘉義市以全市計。直接依行政區分組，無須成交座標。

- 方格與各行政區共用查詢期間內最早的完整買賣年度和最近的完整買賣、租賃年度。完整指四個季包齊備且年度已結束，期末租賃須能辨認出租型態與租賃住宅服務。季包齊備仍可能有登錄落差。
- 上例 X 軸用成屋每坪單價中位數計算年化漲幅，公式為 `((期末 / 期初) ** (1 / 年數) - 1) × 100%`。Y 軸取期末年度每坪月租中位數乘 12，除以同年每坪售價中位數，先統一金額單位。可交換軸或改用期末單價、每坪月租與同層級公式。
- 期初買賣、期末買賣、期末租賃各需 20 筆。未達門檻列出原因。租售樣本可能不同，這是區域粗估，不代表個案淨收益或未來漲跌。

**驗收範圍**涵蓋合成資料、固定解析的 Chrome 落釘操作與一則真實 Pi 跨區問題解析。未跑整份外部模型題庫。

**原始碼閱讀入口（2026-12-09 查閱）**

- `eosphoros-ai/DB-GPT` 的 `packages/dbgpt-core/src/dbgpt/agent/expand/actions/chart_action.py`。追查 SQL、圖表類型與結果如何連結。
- `dataease/SQLBot` 的 `backend/apps/chat/task/llm.py`。追查查詢執行、結果保存和圖表串流。
- `Canner/WrenAI` 的 `docs/core/reference/architecture.md`。研究語意層如何定義指標及規劃 SQL。

## P1：分布與圖表擴充（⑥–⑧）

先把季度表延伸成 **P50 線 + P25–P75 帶**，再以資料量足夠的屋型或地區加入 **Box Plot**。區間描述成交價格分布，不是信賴區間，也不是同一物件的漲幅。分組或跨期比較要顯示各組 `n`、單位與篩選，避免把成交組成差異解讀成價格變動。

| 分析意圖 | 第一批 Chart Registry 白名單 |
|---|---|
| 查數值 | Table |
| 時間分布 | Quantile Band |
| 分組分布比較 | Box Plot |

Registry 由程式依意圖及已驗證的結果型別選元件，組成受 schema 約束的 `DashboardSpec`；只釋出各階段已支援的配對。用固定 Vega-Lite 規格呈現統計圖，用 MapLibre 呈現空間圖層。Agent 不輸出可執行的 SQL、HTML、JavaScript 或任意 Vega-Lite spec。

**驗收：** 測試同一資料範圍下能選到正確的圖，缺少必要欄位或樣本不足時不畫；圖、表與 chat 共用同一份工具證據。

**目前狀態：** 落釘問答已實作折線、長條、直方與散點（`create_chart`，見 P0b 段落）；Box Plot 與 ECDF 已存在於既有圖表。統計圖仍由 JS SVG 固定元件呈現，尚未改用 Vega-Lite。

**後續路線，不是 skeleton 門檻：** Heatmap、KPI delta/sparkline、Point Cluster、Choropleth、時間滑桿、更多 cross-filter、更多圖層與 CSV／HTML 匯出，依使用情境擴充。空間密度與價格圖層分開；Moran、variogram、殘差和模型診斷留給 Research Workspace。等資料量或效能實測有需要，再評估 deck.gl 或向量圖磚。
