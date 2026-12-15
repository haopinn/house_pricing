# North Star：Agentic Geospatial Real Estate Intelligence

> 這份文件定義本 repo 的**終極目標、系統架構與里程碑**。每個 session 開始前先讀這份；所做的工作都應能對應到下方架構圖的某個節點與某個里程碑。
> 最後更新：2026-12-15

## 1. 終極目標

**以自然語言驅動的台灣房地產時空分析、估值與 self-service analytics 平台。**

使用者可以：

- **Exploration Mode**：自己操作疊在 OSM 底圖上的 HTML 地圖、時間軸、篩選器與圖表，瀏覽時空成交資料集。
- **Agent Mode**：用 prompt 詢問，例如「民生東路三段最近一年房價」「這個座標 500m 內的租金」「25 坪、屋齡 15 年的電梯大樓合理價」「幫我做一個比較不同屋齡走勢的 dashboard」。Agent 會解析位置（路名／門牌／經緯度／地號），規劃分析，呼叫 typed tools，回傳有證據支撐的敘述，以及受 schema 約束的地圖或 dashboard。

### 長期投資者的決策情境

「我用自己的錢買房，打算持有 5–10 年。哪些區域值得繼續研究？如果房價下跌或租不出去，我還能持有嗎？」

M02 先讓使用者查核歷史成交、租金與樣本限制，判斷還缺哪些證據。散點圖預設比較圖釘周圍 1 公里內各方格的歷史年化漲幅與毛租金報酬率估計，也可指定跨行政區比較。持有情境試算留待後續。試算須列出貸款、空置、持有成本與轉售價格假設，區分毛租金報酬率、現金流與出售損益。不得用歷史漲幅或假設情境直接推論未來漲跌。

### 核心研究問題（README 主軸）

> **Can an AI agent reliably translate natural-language real estate questions into reproducible spatiotemporal analytics, statistical inference, and interactive geospatial data products?**

**最有價值的資產是經過治理、保留歷史版本、空間定位可靠的房地產資料集，不是 agent，也不是 GNN。** LLM、agent framework 和模型都可以換；資料、data contract、point-in-time 特徵和評估協定則會隨時間累積價值。

## 2. 系統架構

圖中標示的狀態：✅ 已有 · 🟡 進行中／PoC · ⬜ 規劃中 · ⏸ 刻意延後

```mermaid
flowchart TB
  subgraph SRC["① 資料來源"]
    direction LR
    S0["Tier 0 交易<br/>實價登錄 買賣✅ 租賃🟡（主表，僅供 geocoding） 預售🟡<br/>土地／建物／車位明細✅"]
    S1["Tier 1 空間脈絡<br/>NLSC 行政界✅ 地籍／國土利用⬜<br/>都市計畫分區⬜ TDX 捷運／公車⬜<br/>OSM／Overture⬜ 人口⬜ 商工⬜"]
    S2["Tier 2 進階（需 ablation 證明價值）<br/>淹水／液化⏸ DEM⏸ Sentinel-2⏸<br/>學區⏸ 捷運通車史⏸ 利率政策⏸"]
  end

  subgraph ING["② Ingestion 與 Geocoding（Python scripts + systemd）"]
    direction LR
    I1["download / backfill LVR✅<br/>checksum 定址、不可覆寫"]
    I2["prepare_lvr_parquet✅<br/>release-scoped、lineage 欄位"]
    G1["Geocoding🟡<br/>MOA 門牌（主線，以棟為單位、行政區防呆）<br/>地號中心點⏸ 暫停<br/>TGOS 試點<br/>輸出 precision level + 不確定半徑"]
  end

  subgraph WH["③ Lakehouse（Parquet + DuckDB + dbt）"]
    direction LR
    B["Bronze✅<br/>raw ZIP snapshot<br/>hash + release_id"]
    SV["Silver🟡<br/>stg_lvr__*✅<br/>int_transactions⬜ 清理旗標⬜<br/>geocode join⬜ 版本 diff⬜"]
    GD["Gold⬜<br/>point-in-time 特徵表<br/>可比成交 mart<br/>預聚合趨勢 / H3"]
    DQ["DQ／Quarantine🟡<br/>dbt tests✅ preflight🟡<br/>release 摘要⬜"]
  end

  subgraph FE["④ 空間特徵（point-in-time）⬜"]
    F1["H3 cell、捷運／站點距離<br/>分區 spatial join、鄰近成交統計<br/>只能用估價日之前的資料"]
  end

  subgraph ML["⑤ 空間統計與模型"]
    direction LR
    M0["M0 可比成交中位數🟡"]
    M1["M1 Hedonic🟡"]
    M2["M2 GBM（主模型）🟡"]
    M3["M3 SAR / SEM / MGWR⬜"]
    M4["M4 Regression kriging 🟡<br/>LISA 殘差診斷⬜"]
    M5["M5 時空模型⬜"]
    M6["M6 GNN（ablation）⏸"]
    EV["評估協定<br/>temporal holdout · spatial block CV<br/>ST holdout · interval coverage<br/>依稀疏度分組"]
  end

  subgraph SVC["⑥ Serving"]
    direction LR
    T["Typed Tool API🟡（FastAPI + Pydantic）<br/>resolve_location · query_transactions · buffer_search<br/>price_trend · price_distribution · local_moran<br/>find_comparables · valuate · get_context<br/>check_coverage · check_sample_size<br/>create_map_layer · create_chart🟡（落釘問答）"]
    TL["GeoParquet / PMTiles⬜"]
    P0["P0a／P0b 私人 FastAPI 服務🟡<br/>即時讀取 SQLite、互動地圖、固定問答<br/>公開 demo⬜"]
  end

  subgraph AG["⑦ Agent Runtime（LangGraph）🟡 P0a／P0b 固定問答已接 Pi，完整查詢規劃待驗"]
    direction LR
    A1["Intent + 澄清<br/>（歧義路名反問）"] --> A2["AnalysisPlan<br/>Pydantic contract"]
    A2 --> A3["Tool 執行<br/>（agent 不自己算數字）"]
    A3 --> A4["Evidence validator<br/>數字比對 · n / CI · 拒答"]
    A4 --> A5["敘述 + DashboardSpec"]
  end

  subgraph UI["⑧ 前端"]
    direction LR
    U1["Exploration Mode🟡<br/>P0b 全臺 MapLibre 成交群聚、村里年度摘要、本島落釘調查"]
    U2["Agent Mode🟡<br/>落釘多輪問答與 Analysis Evidence<br/>與地圖、圖表共用查詢範圍"]
    U3["Spec Renderer🟡（落釘四種 SVG 圖表）<br/>白名單元件 + 固定圖層型別<br/>只呈現已驗證的結果"]
  end

  subgraph EVAL["⑨ Agent Eval🟡"]
    E1["~100 題 NL benchmark<br/>golden SQL / spatial scope / metrics / spec<br/>intent · location · 時空精度 · grounding · abstention"]
  end

  SRC --> ING --> B --> SV --> GD
  DQ -.-> SV
  DQ -.-> GD
  G1 --> SV
  GD --> FE --> ML
  EV -.-> ML
  ML --> T
  GD --> T
  GD --> TL
  T --> A3
  A5 --> U3
  TL --> U1
  SV --> P0 --> U1
  U2 --> A1
  U3 --> U1
  U3 --> U2
  E1 -.-> AG
```

### 三種 workflow 不要混在一起

| Workflow | 負責 | 現況 → 目標 |
|---|---|---|
| Data（ingest、ETL、DQ、訓練） | 產生可重建的 Gold 層與模型 | `scripts/` + systemd ✅ → Dagster ⏸（等到多個來源有排程依賴時再導入） |
| Application agent（使用者查詢） | 規劃、呼叫 tool、驗證、輸出 spec | LangGraph + Pydantic ⬜（先驗證單輪、限範圍的查詢） |
| Development agent（寫程式、研究） | 開發本 repo | Claude Code / Pi + subagents，讀 `AGENTS.md` |

### Agent runtime 的資料流

```mermaid
sequenceDiagram
  actor U as User
  participant P as Planner (LangGraph)
  participant T as Typed Tools
  participant D as Gold / Models
  participant V as Validator
  participant R as Spec Renderer
  U->>P: 「民生東路三段最近一年房價」
  P->>T: resolve_location("民生東路三段")
  T-->>P: 候選路段 + precision（有歧義時反問 U）
  P->>P: 產生 AnalysisPlan（範圍、時間、屋型、分析、視覺化）
  P->>T: query_transactions / price_trend / check_sample_size
  T->>D: point-in-time 查詢
  D-->>T: 分析結果
  T-->>V: 結果 + 證據 metadata
  V-->>P: 核對有效範圍與數字；n 不足時拒答
  P->>R: DashboardSpec（驗證後的白名單元件與查詢結果）
  R-->>U: 地圖 + 圖表 + 有證據支撐的敘述
```

## 3. 不可妥協的設計原則

1. **Point-in-time correctness。** 每筆估值、鄰近特徵、kriging 或圖結構只能使用估價日之前已公開的資料（交易日、登記日和首次可見日要分開）。2023 年的回測不能用 2026 年的捷運站或商家密度。離線估價實驗中的成交紀錄最早在成交日後第 90 個曆日可用。有可查證且更晚的首次公開日，採較晚日。缺歷史公開日期的回補回測，將 90 天標為代理假設。估價日為 2023-03-31 時，交易日截止為 2022-12-31（含）。
2. **不確定性是產品的一部分。** 每個數字都附樣本數、區間與空間解析度；稀疏時從街廓收縮到行政區（partial pooling），樣本不足就明說「資料不足」。
3. **三種輸出不能混用：** 物件估值（現在合理價）、區域歷史走勢、未來預測。最後一種不做承諾。
4. **Agent 不計算任何數字。** LLM 負責澄清、選擇分析意圖、呼叫工具和敘述。分析工具負責計算，並回傳資料來源、資料版本、有效查詢條件、樣本數 `n`、聚合方式、單位與資料品質警示。敘述中的數字必須能核對工具輸出。
5. **只呈現已驗證的結果。** 系統依分析意圖與結果型別，從白名單選擇圖表或圖層，由固定 renderer 呈現通過 schema 驗證的 `DashboardSpec`。不執行模型產生的 SQL、HTML、JavaScript 或任意圖表規格。
6. **複雜模型要證明自己。** M0→M6 依序比較；新模型必須在 spatial / temporal / ST holdout 上勝過較簡單的模型，才能成為預設。輸了也要記錄成研究結果。
7. **描述性關聯 ≠ 因果。** 例如捷運通車後房價上漲，不代表是捷運造成的；event study 要明確寫出因果假設。
8. **資料治理：** raw 不可覆寫、schema 不符時 fail closed、geocode 要附 precision level、log 不留地址／token（落釘問答紀錄庫例外，見 §8 2026-12-15）。輸出標示「統計推估，非正式鑑價」。公開展示以區域彙總為主（P0b 公開 demo 例外，見 §8 2026-12-15），並保留 OSM ODbL attribution。
9. **同一查詢範圍，同一份證據。** 地圖、圖表與 Agent 共用同一次操作讀取的已提交資料，以 `revision` 標示版本。不同查詢範圍（例如全臺地圖與所選村里）可以是不同次讀取、各有 `revision`；同一範圍的圖表與問答共用同一次讀取。日期、空間範圍與交易篩選一致。Agent 預設沿用頁面選取，若無法按指定範圍回答，應明示原因。離線分析用 pin／build 的快照與 SHA-256 重現結果。

## 4. 里程碑

每個里程碑都要能獨立驗收。**先打通一條 vertical slice**：實價登錄 → geocoding → DuckDB/dbt → 地圖查詢 → 房價趨勢 → agent tool calling → HTML dashboard。之後的工作是擴充這條已能運作的產品線，不是開發彼此沒串起來的技術模組。

| # | 里程碑 | 驗收條件（exit criteria） | 狀態 |
|---|---|---|---|
| 01 | **Spatial Data Foundation**（DE / GIS） | 多個 release 可安全重跑；`int_transactions` 含清理旗標與車位拆分；geocode 附 precision（目前未實作）並 join 進 Silver；門牌覆蓋率門檻（待定）；release DQ 摘要；GeoParquet 匯出 | 🟡 買賣 15 季已回補（1.3M 列）、staging + dbt tests 完成；MOA 門牌改以棟查詢：80,338／493,903 棟已定位（16.3%，含租賃，2026-12-10），買賣成交已定位 227,867 列；地號中心點 9,598／228,954（4.2%）暫停 |
| 02 | **Interactive Housing Explorer** | 可用路名／座標搜尋，在地圖上看到可比成交、時間篩選與趨勢（附 n）；互動地圖與摘要每次動作讀取同一版本 | 🟡 P0b 已驗證全臺地圖、村里選取、年度摘要與即時讀取；位置搜尋及時間篩選待做；可下載 HTML 報表已於 2026-12-03 移除 |
| 03 | **Spatial Data Science** | Global/Local Moran（原始價與殘差）、regression kriging 與 variogram 診斷、權重矩陣敏感度分析，並寫成研究文件 | 🟡 行政區尺度 kernel/kriging PoC（未採用）；逐點 regression kriging 內插 PoC 與 variogram 診斷（非 point-in-time，未取代 baseline） |
| 04 | **AVM** | M0–M4 在三種協定下比較；P10/P50/P90 區間 coverage 已校準；依稀疏度報告；MLflow 紀錄 | 🟡 M0 MAE 75k、ExtraTrees 59.8k 元/坪（單一時間窗）；單一模型（成屋、預售、租金）通過驗證並採用（成屋 MAE 5.15 萬元/坪、誤差第 95 百分位 15.7，n=18,285；95% 區間涵蓋率 95.0%） |
| 05 | **Agentic Self-service Analytics** | Typed tools + AnalysisPlan + validator + DashboardSpec renderer；Agent Mode 可完成 §1 的範例 prompt | 🟡 落釘多輪問答、題庫與證據面板（見 [Phase Path](phase-path.md#p0b-落釘多輪問答)）；落釘問答已可由 `create_chart` 出圖（折線、長條、直方、散點，圖表與回答共用 `revision`），瀏覽器檢查待驗證；地名解析與完整 DashboardSpec 待做 |
| 06 | **Advanced Research & Agent Eval** | GNN／時空模型 ablation；約 100 題 spatial agent benchmark，比較不同 agent 設計 | ⏸ |

**目前焦點：M01 → M02 的 vertical slice。** 先做單一行政區的地圖、統計與限範圍的 LangGraph 問答，驗證 M05 所需的資料與證據契約，不提前展開完整 Agent Mode。實作順序與驗收見 [Phase Path](phase-path.md)；都會區 MVP 的範圍仍見 §7。

## 5. 技術選型

| Layer | 已採用 | 規劃 | 延後 |
|---|---|---|---|
| 環境 | Python 3.12、uv | | |
| Storage / Engine | Parquet、DuckDB、dbt-duckdb、Polars | DuckDB Spatial、GeoParquet、H3 | |
| Orchestration | scripts + systemd user units | | Dagster |
| DQ | dbt tests、pytest | Pandera | |
| Spatial | NLSC 界線 | GeoPandas、Shapely、pyproj、PySAL、PyKrige／GSTools | |
| ML | scikit-learn（PoC）| LightGBM／CatBoost、MLflow | PyTorch Geometric |
| Agent | LangGraph、Pydantic、pydantic-ai（落釘問答的模型呼叫）、Pydantic Evals（題庫評測） | | |
| Serving / UI | | FastAPI、MapLibre、Vega-Lite、PMTiles | deck.gl、DuckDB-WASM（視資料量） |

新增依賴前先確認它服務哪個里程碑；不要一次裝齊整份清單。

## 6. Scope guard：避免發散

開始任何工作前，先回答三個問題：

1. **對應哪個架構節點（①–⑨）和哪個里程碑？** 無法對應就先停下來問使用者，或記到 §8 的 backlog。
2. **是否屬於目前焦點里程碑？** 若要跳到後面的里程碑（例如 M01 還沒完成就做 agent 或 GNN），要先經使用者同意。
3. **新增資料來源或模型時：** 它服務哪個特徵、哪個評估？Tier 2 資料要先有 ablation 計畫；新模型要先有能勝過的 baseline 和評估協定。

Session 結束時：

- 若有節點或里程碑狀態改變，更新 §2 的圖示和 §4 的狀態欄。
- 重要決策或取捨記到 §8 的決策紀錄（一行，附日期）。
- 研究結果寫在 `research/`，並從這裡連結過去；這份文件只放摘要。

## 7. 待決事項

- **MVP 地理範圍：** 預設雙北（資料密、捷運完整，空間 PoC 也用雙北），尚待使用者確認。
- **地址揭露精細度（M01 阻塞）：** 批次資料的門牌是完整門牌還是區間，要依 release 逐期檢查；這會決定 precision level 的分布。2026-12-03 粗估：16 release 的 review 列中 4,162／86,655（4.8%）含數字區間或連字號（連字號可能是地號，未分開統計）；處理方式待定：排除、區間中點或另表。
- **門牌 precision level（M01）：** 4,943 個門牌（約 6%）與 5–51 個不同門牌共用同一座標，疑為道路中心點；使用者認為可暫作 proxy，標記規則待定。MOA 回應的 `Method`（TGOS／ESRI）自 2026-12-10 起存入 `locations.provider`，可作為判定依據。
- **MOA／TGOS 批次授權與額度：** 正式啟用條件見 `research/overnight-address-geocoding.md`。P0b 公開 demo 會顯示 MOA 定位的逐筆成交點；批次用途、資料留存與再散布確認前，這是已知風險。
- **都市計畫分區與國土利用圖資：** vector bulk download、歷史版本與再散布授權尚未逐一查證。
- **OSM tile provider：** 公開服務時要改用符合使用政策的 provider 或自架 tiles。

## 8. 決策紀錄與 backlog

| 日期 | 決策 |
|---|---|
| 2026-11-24 | 行政區尺度 kriging 未採用：variogram range 碰上界，且 MAE 不如行政區 Ridge／ExtraTrees（`research/spatial_valuation_poc.md`） |
| 2026-11-28 | 確立本文件為 repo 北極星；Dagster 延後，先以 scripts + systemd 運作 |
| 2026-11-29 | 地圖、圖表、Agent 共用查詢範圍與證據；以 [Phase Path](phase-path.md) 管理實作順序與驗收 |
| 2026-12-01 | P0a 服務走 loopback／SSH；離線 HTML 只含彙總；兩題固定 Chat 只外送指令、問題和分類 schema |
| 2026-12-02 | P0a 固定問答改由 LangGraph 呼叫 Pi JSON CLI，以既有 openai-codex 登入使用 GPT-6 Luna。 |
| 2026-12-03 | P0a 預設同時載入已匯入的 2022–2026 年中山區成交。滿版地圖用數字群聚呈現成交密度，摘要與問答沿用同一啟動快照。 |
| 2026-12-03 | [村里界接入 P0b 試算](../research/nlsc-village-boundaries.md) 核對中山區 347 筆已定位成交皆唯一落里，並驗證分里季度統計。 |
| 2026-12-03 | P0b 第一個空間單位改用 NLSC 村里界（只計唯一落里的已定位成交），H3 延後；村里年度統計 n=0／1–9／≥10 分別顯示無已定位成交、樣本不足與中位數。見 [Phase Path](phase-path.md#p0b-village村里界取代-h3-作為第一個空間單位)。 |
| 2026-12-03 | P0b 村里年度中位數門檻由 n ≥ 10 改為 n ≥ 5（n 1–4 樣本不足），取代前一列的門檻；村里圖形排除宜蘭縣龜山島。 |
| 2026-12-03 | [逐點 regression kriging 內插 PoC](../research/point_kriging_poc.md)（雙北住宅大樓 n=1,456，交易日 2022-08 至 2023-03，10-fold × 3，四種切法）：Ridge＋逐點 kriging 的 MAE 比行政區尺度低 25%–42%，但沒有明顯勝過含座標的 Extra Trees。橫斷面內插、非 point-in-time，不取代 baseline；待 geocoding 覆蓋後做往前時間回測。 |
| 2026-12-03 | M01 改以門牌為主：locations 只跑門牌，地號中心點與 house-pricing-moa-history 服務暫停；門牌失敗列延後 300 秒、同列 3 次後標 unknown，取代全類別冷卻。 |
| 2026-12-03 | P0a 開頁或提問、P0b 開頁、選里或提問時，直接讀取一次已提交的 MOA SQLite 定位。地圖、摘要與問答共用 `revision`。兩個服務移除 HTML 報表按鈕與 `/report.html`。 |
| 2026-12-03 | MOA 寫入門牌定位時，同一交易以 `location_key` 和 NLSC SHA-256 記錄落里。P0b 按鍵讀取村里代碼，核對點位後使用。缺漏時以同一版界線判斷。見 [資料層](p0a-data.md)。 |
| 2026-12-03 | P0b 選里與問答只讀所選村里外框（外擴約 100 m）內的定位，再依村里代碼精確過濾；`revision` 按查詢範圍計，全臺點只在開頁與清除選取時重讀。取代同日「地圖、摘要與問答共用 `revision`」對 P0b 的部分。見 [Phase Path](phase-path.md)。 |
| 2026-12-03 | MOA 門牌佇列改為先爬 P0b 合格成交（房地(土地+建物)、2022–2026、單價>0、非排除區域、非衝突群組）背後的門牌；套用時待爬門牌中 361,959 優先、462,320 排後。見 [資料層](p0a-data.md)。 |
| 2026-12-06 | P0b 加入雙北落釘調查。成屋以即時 MOA SQLite 關聯成交，預售以現有 ZIP 關聯官方點位。訓練資料獨立留供回測。先開放歷史調查，估價須通過回測與區間校準。見 [Phase Path](phase-path.md)。 |
| 2026-12-06 | 04 AVM 的 MLflow 紀錄以本機 SQLite（`data/mlflow`，與 MOA 分開）實作：每市場一 run，只有 published 模型註冊為 `pin-valuation-resale`／`-presale`，champion 別名由人工 promote，serving 只讀結構化 JSON，不載入 pickle。監測為獨立 SQLite 彙總，只記流量而非準確度。見 [Phase Path](phase-path.md)。 |
| 2026-12-10 | [全臺成屋時序回測](../research/national_resale_backtest.md) 使用 2022 訓練、2023 測試（16,793 筆、19 縣市），以成交日加 90 天近似歷史可用日。局部修正主門檻 5 地點（覆蓋率 62.4%），10／20 地點做敏感度比較。五方法共同測試列（10,473 筆）的 Extra Trees MAE 最低（54,654 元／坪）。4–12 月固定測試（10,962 筆）的 2 km 區塊診斷中，Extra Trees MAE 從 51,710 升至 61,866 元／坪。報告附洩漏檢查、測速、殘差分布與 P0b 行政區圖層。 |
| 2026-12-10 | 落釘面板開放自由輸入與多輪追問（提前做 M05 的一部分）。問題文字與查詢條件經 Pi 送 OpenAI，座標與行政區不外送，取代 2026-12-01「只外送固定題目」對此面板的限制。模型只輸出要改的條件，SQL 由程式產生。 |
| 2026-12-10 | 合理價改用可解釋的 Ridge＋行政區（M1）。雙北 2026-06-11 起的時序留出 n=3,005，MAE 11.0 萬元/坪；同批行政區×屋型中位數 13.2，Extra Trees 10.3；80% 區間涵蓋 78.7%。未做空間留出，只以「實驗性」顯示。 |
| 2026-12-10 | MOA 門牌以棟為單位查詢：去樓層、保留 `號之N`（`號之N` 後直接接阿拉伯數字樓層時有歧義，整串保留）。既有 629,017 個樓層列併入棟列，同棟取最早查到且在區內的點，備份在 `data/geocoding/moa-locations/backups/`。寫入時檢查點位須落在門牌的行政區，否則改 review。既有 917 個區外或無村里的點降為 review。租賃主表（15 季、544,336 列）建 Parquet 並入列。待查由 756,075 降至 408,191（含租賃），以 3 秒一筆計約 14 天。 |
| 2026-12-10 | 落釘摘要與問答由雙北開放到臺灣本島 19 縣市（取代 2026-12-06 的雙北範圍）；離島仍不支援。新竹市、嘉義市的實價登錄不分區，行政區統計以全市計。估價回歸、訓練資料與 `/api/pin-investigation` 維持雙北，外縣市估價只列相似成交。 |
| 2026-12-10 | 落釘統計把預售屋與成屋分開。完工日晚於交易日的成交是預售屋（281,496 筆），原先誤當「缺完工年月」丟掉；現以簽約日另畫一條線，不併入成屋中位數，因為交屋後才登錄，近年筆數會偏少。完工年月空白的 4,913 筆視為屋齡未知的成屋，只排除在屋齡相關分析之外。 |
| 2026-12-10 | [樹模型估價評估](../research/tree_valuation.md)：樹＋座標在時間留出（n=4,980）MAE 6.19 萬元/坪，Ridge 8.48；空間與時空留出、雙北也都贏。80% 區間涵蓋率 85.3% 超出 75–85%，依事先訂的規則不換上線。加入預售屋訓練沒有幫助。 |
| 2026-12-10 | 租金不併入房價模型。租金當變數或混進訓練，在 2025 兩個時間窗（有座標測試列 n=5,814、5,439）都沒有改善估價；整戶住宅租約 84% 是租金受限的社會住宅包租代管。租金另建模型。 |
| 2026-12-10 | 合理價改用樹＋座標，涵蓋本島，取代同日的雙北 Ridge。修正區間校準後以 2026-06-11 起的成交驗證（n=2,636）：MAE 6.29 萬元/坪，Ridge 8.33，80% 區間涵蓋率 76.3%。測試不足 100 筆的縣市區間偏窄，回答會加註。「各變數影響」仍由 Ridge 產生。 |
| 2026-12-10 | [單一模型](../research/single_model.md)：成屋、預售、租金共用一組樹，類型是一個變數，取代同日「租金不併入房價模型」與樹＋座標模型。成屋 MAE 5.13 萬元/坪（原線上 5.66，n=17,301），租金 141 元/坪/月（n=4,361）。預售區間涵蓋率 70.8%，未達 75%，先不開放。 |
| 2026-12-10 | 備註為親友、急買急賣等非一般交易（成屋 27,556 筆）從訓練、驗證與落釘統計一起排除，原先都沒有排除。地圖點與村里年度表未改。 |
| 2026-12-11 | 估價區間改用「模型截止之後才簽的成交」校準，三種類型都套用，並開放預售估價，取代 2026-12-10「先不開放」。四個時間窗合併，預售涵蓋率 70.8% → 78.9%（n=47,320），成屋 79.7%，租金 79.7%。見 [單一模型](../research/single_model.md#區間校準)。 |
| 2026-12-13 | 加入長期投資者 P4 陳冠宇，從自有資金買房、持有 5–10 年的角度審閱風險揭露。M02 先驗證歷史證據與預測拒答，跨區篩選與持有情境試算列入後續。 |
| 2026-12-13 | 落釘問答實作 `create_chart` 白名單工具（折線、長條、直方、散點）。圖表由參數化 SQL 產生，與回答共用同一 `revision`；缺期與樣本不足不補零、不畫點；縣市與全臺比較只用區域指標散點，未納入區域列出原因。Chrome 合成案例已核對。見 [Phase Path](phase-path.md)。 |
| 2026-12-14 | 落釘概覽改以年度平均單價分列成屋與預售屋。投資散點圖先限制圖釘半徑，再依 500 公尺方格分組。圖表版本只記在問答日誌。見 [Phase Path](phase-path.md)。 |
| 2026-12-14 | 估價區間由 80% 改為 95%，寬度取校準誤差第 95 百分位；門檻在執行前訂為涵蓋率 92–98%（全期與 2026 年起、三種類型）。當日驗證全數通過：成屋 95.0%（n=18,285）、租金 94.1%（n=4,613）、預售 92.9%（n=47,320），發布 `single-2026-12-14.json`。驗證檔記錄區間水準與門檻，publish 拒絕不一致的驗證檔；模型檔改用 schema 2，舊版讀取程式會拒絕，避免把 95% 區間標成 80%。取代 2026-12-11 的 80% 區間。見 [單一模型](../research/single_model.md#區間校準)。 |
| 2026-12-14 | [本機 Qwen 落釘問答 PoC](../research/local_qwen_pin_poc.md)：同一 54 輪題庫各跑一次，查詢狀態及意圖全對的輪數為原版 Qwen 33、僅調提示詞 40、分流加程式校驗 53、現行 Luna 50。分流版與 Luna 的分類耗時中位數分別為 1.60 秒與 6.19 秒（Luna 含 Pi 啟動）。P0b 加 `--local-qwen` 開關，預設仍用 Luna。題庫都用於調整，獨立題庫、正式資料與併發未測，不據此替換。 |
| 2026-12-15 | 本機 Qwen 回歸防護：CI 回放錄好的 Qwen 回覆（以請求 body 的 sha256 為索引，只存 Patch 欄位），本機 GPU 用 `qwen_replay` 把三份題庫各重錄 3 次，「3 次都對」的輪次列為基準，有輪次退步時不寫檔。首次錄製 golden 52／54（前一天 53），`C-corrections` 第 4 輪跨日改變，原因未查明。見[本機 Qwen PoC](../research/local_qwen_pin_poc.md#回歸防護ci-回放與本機重錄)。 |
| 2026-12-15 | 落釘問答未指定期間時一律從 2017 年起。圖表未指定粒度時按年，期間 36 個月以內或使用者指定每季才按季（原為 36 個月以上按年）。本機 Qwen 加「屋型不限」校驗，從原句補回三種屋型。題庫 `C-chart-follow-up` 第 1 輪改為不改期間。重錄後 golden 54／54、qwen_checks 22／22、qwen_recheck 12／12，3 次一致，基準 88 輪。 |
| 2026-12-15 | ⑨ 評測框架選 Pydantic Evals（`pydantic-evals`，可單獨安裝，不換 agent 框架），取代 §5 原列的 DeepEval 候選。理由：Pydantic 與 LangGraph 已在用，Dataset／Case 對應現有題庫，自訂 Evaluator 可沿用逐欄位評分，`repeat` 支援多次執行。LLM 評審（`LLMJudge`）等落釘回答出現模型產生的文字時才加，目前回答由程式產生。遷移 `run_eval` 與 `qwen_replay` 待做。 |
| 2026-12-15 | P0b 公開 demo 架在 homelab，經 Cloudflare 網域＋named tunnel 公開，任何人免 VPN 可開。內容與本機 P0b 相同，含逐筆成交點與落釘調查，是原則 8「以區域彙總為主」的例外；MOA 授權風險見 §7。對象只有使用者本人與 recruiter，本機 Qwen `--parallel 1` 足夠；公開實例不接 Luna，因為個人訂閱不得供公開服務。取代 2026-12-01「P0a 服務走 loopback／SSH」對公開實例的部分。落釘對話留在記憶體，上限 500 個，超過刪最舊（合成資料約 67 KB／兩輪對話）。 |
| 2026-12-15 | 落釘問答的模型呼叫改經 pydantic-ai（`app/llm.py`）：本機 Qwen 走 OpenAI 相容介面，Luna 由 `PiModel` 包住 Pi CLI。回覆不符 schema 重試 1 次；本機 Qwen 回覆經原句校驗後會改變合併條件時，附上應改欄位再問 1 次（88 輪中 21 輪）。不設雲端備援。關掉框架的 system 說明訊息與嚴格 schema 轉換後平價：golden 54／54、qwen_checks 22／22、qwen_recheck 12／12，3 次一致；golden 分類耗時 p50 1.77 秒、p95 4.62 秒。題庫評測改由 Pydantic Evals 執行，與舊 runner 結果相同，取代同日「遷移待做」。Luna 經 `PiModel` 54 輪 50／54，與 2026-12-14 相同，逐輪差異為模型變異。見[本機 Qwen PoC](../research/local_qwen_pin_poc.md#改用-pydantic-ai-與-pydantic-evals2026-12-15)。 |
| 2026-12-15 | 落釘問答每輪（含失敗）寫入本機 `data/p0b/chat_traces.sqlite`：問題原文、圖釘座標、模型全部請求與回覆、節點耗時、合併前後條件與 SQL 參數。使用者決定保存原文與座標、不自動刪除，公開實例也記錄並在頁面告知；檔案 0600、不進 Git。這是原則 8「log 不留地址」與 AGENTS.md 同條規則的例外；服務日誌維持不記。不用 LangSmith（雲端）與 MLflow tracing（較重、預設抓全部提示詞）。 |

Backlog（已想到、但不在目前焦點）：租賃明細表、dbt 與租金分析、預售屋納入共用資料管線、捷運 event study、商圈情報（另一條產品線）、Sentinel-2 綠覆率、土地交易（298,373 列，22.7%）進地圖與估值（待地號策略決定）、地號中心點恢復（暫停中）。

## 相關文件

- [開放資料深度探索與 infra 藍圖](../research/real-estate-open-data-deep-dive.md)
- [時空估價研究](../research/taiwan-housing-spatiotemporal-valuation.md)
- [空間估價 PoC](../research/spatial_valuation_poc.md) · [逐點 kriging PoC](../research/point_kriging_poc.md) · [PyCaret baseline](../research/pycaret_ml_poc.md)
- [MOA geocoding 長跑](../research/overnight-address-geocoding.md) · [TGOS 試點](../research/tgos-geocoding-pilot.md) · [MOA 地號查核](../research/moa-parcel-pilot.md)
