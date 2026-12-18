# Phase Path：M01、M02 收尾

[North Star](north-star.md) 定義長期契約；本頁記錄目前焦點（M01、M02 收尾）的實作順序與驗收。這是計畫，不代表功能已完成。已完成的階段只留摘要與現行操作；歷史驗收細節見 git 歷史與[決策紀錄](decision-log.md)。

```
P2a dbt Silver  ∥  P2-R 事件研究先導（只產研究文件）
→ P2b 路段 → P2c 收尾（含公開實例彙總化）
→ P3 區域篩選＋前瞻展望 → M04 捷運距離特徵
```

M04、M05 擴充暫停至 P2c 完成（修 bug 除外）。

## P0a：Walking skeleton（已於 2026-12-16 移除）

固定 2022–2026 年臺北市中山區成交，每次動作從 MOA SQLite 讀取已提交定位，MapLibre 地圖加兩題固定問答（LangGraph → Pi／Luna）；2026-12-03 驗收。P0b 取代後移除；Pi 呼叫移到 `app/llm.py`。資料層說明留在 [P0a 資料層](p0a-data.md)，`scripts.p0a_data` 仍供 P0b 使用。

## P0b：村里年度成交探索（④、⑥–⑧）

第一個空間單位採 NLSC `2026-08-17` 版村里界，只計唯一落入一個具名村里的已定位成交（`status = assigned`），排除宜蘭縣龜山島。[村里界研究](../research/nlsc-village-boundaries.md)。選里面板將在 P2c 以路段取代；村里界繼續用於圖釘落區與 geocode 行政區防呆。

- **啟動：** `uv run --locked --extra p0b python -m app.p0b [--port 8001]`，綁 `127.0.0.1`。公開 demo 是 user unit `house-pricing-p0b-public`（port 8000，`--public-origin https://<host> --local-qwen`，公開實例不得用雲端模型），經 Cloudflare tunnel 轉入。
- **讀取：** 每次開頁、清除選取、選里或問答，從 MOA SQLite 讀一次已提交的定位。`/api/overview` 讀全部定位；`/api/scope` 與村里問答只讀所選村里外框（外擴約 100 m）內的定位，再依村里代碼精確過濾。`revision` 按查詢範圍計（P2a 改為 dbt build ID）。
- **村里摘要：** `/api/villages` 依視窗載入多邊形（zoom ≥ 11）；`/api/scope` 與 `/api/chat`（兩題固定問答）回傳村里年度表（2022–2026；n=0 無已定位成交，n 1–4 樣本不足，n ≥ 5 才給中位數）。
- **前端：** 全臺滿版地圖與群聚。滑過成交點顯示該位置摘要，點一下顯示全部成交明細（含門牌，`/api/deals`；公開實例將在 P2c 關閉）。
- **離線建置（保留）：** `scripts/p0b_data.py build` 讀取已釘選的 LVR release 與 MOA 定位狀態，輸出新目錄與含 SHA-256 的 `manifest.json`；既有目錄不覆寫，界線 hash 不符即失敗。

### P0b 落釘調查（③–⑥、⑧）

私有地圖可放置或拖曳圖釘。`/api/pin-investigation` 查詢雙北 1 公里內近五年的住宅大樓與華廈。成屋每次查詢以一次唯讀 SQLite 交易取得附近已提交的 MOA 點位，再關聯既有成交 Parquet。地圖彙總點、季度中位數及 95% 信賴區間共用同一查詢結果。預售價格沿用本機 ZIP，點位取自當次讀取的官方 CSV。服務啟動可選用經核准的模型參數。

訓練資料包供離線重現與回測。重跑同一版資料時可傳入原資料包及新模型檔名。使用更新資料時先建置新包，再指定新模型檔。回測通過的鎖版參數可用 `--pin-model` 載入，呈現經校準的 80% 單戶預測區間（`scripts/pin_valuation_model.py` 的 `QUANTILE = 0.8`）。落釘問答的合理價改用[單一模型](../research/single_model.md)，為 95% 區間。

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

每輪回答下有 👍／👎（`POST /api/feedback`，同源 JSON），寫入同檔的 `feedback` 表：以 `(thread_id, turn)` 為鍵，每輪一列，後送的覆蓋先送的，只接受 `turns` 已記錄的輪。👍 立即送出；👎 先送出不帶原因的 👎，再展開選填表單：原因代碼多選（`wrong_numbers`、`misunderstood`、`bad_chart`、`wrongly_refused`、`slow`，去重排序存 JSON），自由文字 strip 後最多 500 字。寫入失敗回 503，回饋內容不進服務日誌。查詢範例：`sqlite3 data/p0b/chat_traces.sqlite "SELECT f.at, f.rating, f.reasons, f.comment, t.question, t.answer FROM feedback f JOIN turns t USING (thread_id, turn) ORDER BY f.at DESC LIMIT 20"`。

落釘後可用自然語言連續追問臺灣本島的成屋成交（2026-12-10 起由雙北開放到本島 19 縣市）。模型（預設 Pi，`gpt-6-luna`）每輪只回傳要改的條件，程式合併到 LangGraph 保存的狀態，再執行參數化 DuckDB SQL。座標只來自頁面。對話存在記憶體，服務重啟即清空。對話被清空或超過 500 個被移出後再問，伺服器會發新的對話識別碼，從第 1 輪重來，所以 `(thread_id, turn)` 不會重複。落釘面板自 2026-12-10 起移除查詢表單，一落釘就顯示 1 公里內自 2017 年起的年度平均單價圖（公寓、華廈、住宅大樓，與問答同一份資料，`/api/pin-overview`）。成屋畫實線，官方預售屋簽約紀錄畫虛線，分市場按年計算平均。年份只顯示年，兩個市場各標最新採計月份。缺值斷線。成屋的 95% 信賴區間以成交位置為單位重抽樣。`/api/pin-investigation` 保留。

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

## P2a：dbt Silver（①–③、⑥；M01；P1–P4 的資料可信度，H2）

把 `app/analysis_query.py` 的 `load_book`、`read_points` 與 `scripts/pin_valuation_data.py` 裡的 Silver 邏輯搬進 dbt，app 只讀 dbt 產物。暖身已完成：移除 P0a（2026-12-16）。

- `prepare_lvr_parquet` 加 `location_key` 欄；地址正規化（`classify`、`location_key`）留在 Python，dbt 只做 join。
- dbt profile 以 `attach`（`type: sqlite`、`read_only`）讀 MOA SQLite 快照。staging 補 `stg_lvr__sales`／`__presale`／`__rent`、`stg_moa__locations`、`stg_moa__location_villages`。
- intermediate：`int_deals__candidates`（民國日期、萬元/坪、車位拆分、屋齡）→ `int_deals__flagged`（特殊交易、單價範圍，即清理旗標）→ `int_deals__deduped`（跨 release 去重）。
- marts：`fct_deals`、`fct_deal_members`、`fct_located_deals`，以 `external` 寫 Parquet；每次 build 寫新目錄，dbt tests 通過後 app 才切換。
- 每日 build：systemd timer；build 前用 SQLite backup 拍快照並記 SHA-256；`revision` 等於 build ID。app 每次 build 後載入一次記憶體，不在每次請求查硬碟。
- geocode precision：`building`／`road_center`（同座標被 5 棟以上共用）＋`provider`。
- 訓練資料包改讀 dbt 產物，作為 Gold point-in-time 特徵表的起點。

**驗收：**
- 對等檢查：`fct_deals` 與現行 `load_book().deals` 逐列相等，合成 fixture 與正式資料各跑一次。
- dbt tests 產出 release DQ 摘要，含逐年定位覆蓋率。
- 效能：記錄每日 build 耗時，以及改版前後 `/api/ask`、`/api/pin-overview` 的 p50／p95（現況每次請求重讀點位 1.41–1.46 秒，499,060 列）。
- 刪除 Python Silver 路徑後全套測試通過；README 附 `dbt docs` lineage。

## P2-R：事件研究先導（與 P2a 平行；⑤；M06；P4，H3）

回答前瞻展望的關鍵問題：宣布之後，受影響區是否仍跑贏同縣市其他區？只產研究文件，不碰 app。

- 人工事件表 5–10 件，2020 年後宣布（新廠、科學園區、捷運新線），每件附宣布日與來源。
- 用現有 Parquet 以 DuckDB 算行政區季度單價；受影響區對同縣市其他區，看宣布前 8 季到後 12 季。
- 門檻在執行前寫入研究文件：宣布前兩組走勢平行；多數事件宣布後有持續的超額漲幅。

**驗收：** `research/event_study_pilot.md` 附事件表、樣本數、時間窗與結論；未通過也記錄（原則 6）。宣布前資料不足而需補 2012–2016 季包時，先徵求使用者同意再下載。

## P2b：路段（③、⑥、⑧；M02；P1、P4，H2）

- dbt `dim_road_segments`：鍵為縣市＋行政區＋路名＋段，取自門牌字串（區間門牌也能落到路段）。
- 核心指標 mart（[North Star §1](north-star.md#1-終極目標)）的棟、路段、行政區版本，附 `n` 與層級。
- 路名搜尋 API 與 UI，路段與行政區並列；落釘面板加「所在路段」。

**驗收：** 路段 regex 在 10 年門牌上的命中率有實測；沒有座標的成交也算進路段統計；樣本不足時沿 棟 → 路段 → 行政區 退回並標示層級（原則 2）。

## P2c：收尾（⑥、⑧；M02；P1–P4，H1）

- 時間篩選 UI。
- 選里面板換成路段；刪除 `/api/villages`、`/api/scope` 與村里固定問答 `/api/chat`。
- 公開實例彙總化：伺服器端彙總群聚，關閉逐筆點位與 `/api/deals`（原則 8）。

**驗收：** M02 驗收條件全數通過；測試斷言公開實例的回應不含逐筆座標與門牌。

## P3：區域篩選＋前瞻展望（⑥–⑧；M05；P4，H1、H3）

- 不需落釘的條件篩選入口：LLM 把問題轉成篩選規格（指標、門檻、範圍、排序），工具計算排名。
- 排名只用歷史指標：設最低 `n`；以同棟重複交易或特徵調整指數處理組成偏誤；標示均值回歸；回答附「歷史表現，不代表未來」。
- P2-R 通過時，加入「事件驅動的相對展望」欄與事件圖層（附日期與來源）。

**驗收：** 篩選規格到排名的每個數字都對得回 mart；`n` 不足的區域不上榜；P2-R 未通過時不出現展望欄。

## 之後：M04 捷運距離特徵（④、⑤；M04；P1、P2，H3）

- 捷運站點與通車史（Tier 1）做成 dbt 第一張 Gold point-in-time 特徵表：估價日只用已通車的站。
- Ablation：時間、空間區塊、時空留出的 MAPE；空間區塊改善最關鍵。未改善就記錄為不採用。
