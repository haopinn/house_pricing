# 台灣房價時空分析：可追溯的地圖、估價與自然語言問答

[![CI](https://github.com/haopinn/house_pricing/actions/workflows/ci.yml/badge.svg)](https://github.com/haopinn/house_pricing/actions/workflows/ci.yml)

> **Can an AI agent reliably translate natural-language real estate questions into reproducible spatiotemporal analytics?**

一個從零打造的個人專案：從內政部實價登錄的原始 ZIP 開始，一路做到門牌定位、DuckDB／dbt 倉儲、估價模型，以及可以用自然語言提問的地圖服務。

核心原則是 **LLM 只負責理解問題，從不計算數字**。畫面上的每個數字都來自參數化 SQL、確定性計算或通過驗證的模型；每個查詢結果都附上 SQL、參數、樣本數 `n` 與資料範圍，可以逐一追查。

![落釘問答出圖：附近與行政區的年度走勢、追問「改成每季」、跨縣市各行政區的年化漲幅與毛租金報酬率散點，最後展開 Analysis Evidence 的 SQL](docs/screenshots/pin-charts.gif)

<sub>落釘後用自然語言要圖，追問時沿用前一輪條件；跨區散點列出納入與未納入的行政區。真實資料與真實 LLM 解析（2026-12-14），每題等待 LLM 的約 8 秒已剪成 1 秒。</sub>

![落釘問答：圖釘 1 公里內的季度走勢、與行政區的比較，以及展開的 Analysis Evidence（SQL 與參數）](docs/screenshots/ask.png)

<sub>落釘後問「近一年走勢」：答案、季度圖表與 Analysis Evidence（SQL、參數、樣本數）。</sub>

![村里探索：成交密度群聚，選取的村里顯示年度筆數與單價中位數](docs/screenshots/explore.png)

<sub>點選村里，看各年已定位成交的筆數與單價中位數。兩張截圖都是真實資料（2026-12-13），只顯示群聚彙總，不顯示逐筆成交。</sub>

![架構圖](docs/architecture.png)

<sub>原始碼在 [`docs/architecture.mmd`](docs/architecture.mmd)；完整的目標架構與里程碑見 [`docs/north-star.md`](docs/north-star.md)。</sub>

**名詞：** P0b 是目前的地圖服務；「落釘」是在地圖上放一根圖釘，查詢附近的行情；MOA 是門牌定位服務；NLSC 是國土測繪中心的村里界；Pi 是服務用來呼叫 LLM 的 CLI。

## Highlights

| Design | How | Where |
|---|---|---|
| **The LLM never computes numbers** | Each turn the LLM returns only a `Patch`: the query fields this sentence changes. `Patch` is a strict Pydantic model with enum or bounded fields and no extra keys, so a prompt injection can at most change a filter. Program code merges state, runs SQL and writes the answer from templates. | [`app/analysis_chat.py`](app/analysis_chat.py) |
| **Refuses when it should** | Code enforces: pins off the main island are refused, `n < 5` gives no median, `n < 20` is flagged, missing inputs trigger a follow-up question. Forecasts, other places and requests for raw SQL are classified as unsupported and answered without running a query. | [`app/analysis_query.py`](app/analysis_query.py) |
| **Every answer is traceable** | Each query answer expands into Analysis Evidence: SQL and parameters, spatial scope, where each filter came from (this turn / carried over / default), `n`, data freshness, model version and an execution trace. Offline builds are reproducible from SHA-256 manifests. | [Phase Path](docs/phase-path.md#p0b-落釘多輪問答) |
| **Whitelisted charts** | The LLM fills only a typed `Patch.chart`; `create_chart` draws line, bar, histogram and scatter charts from the same parameterized query as the answer. Follow-ups edit the chart ("改成每季"), and a district-level scatter compares annualized price growth with gross rental yield across neighbouring counties, listing the districts left out and why. | [`app/charts.py`](app/charts.py) · [`app/chart_regions.py`](app/chart_regions.py) |
| **Point-in-time evaluation** | A deal counts as public on the later of its deal date + 90 days and the end of the quarter its release first appeared. Temporal backtests and interval calibration use only deals public before the valuation date. | [Single model](research/single_model.md) |
| **Immutable raw data** | Raw ZIPs are stored by SHA-256 and written via temp file + replace; Parquet is partitioned by release; a header or schema mismatch fails closed. | [`scripts/`](scripts/) |
| **Gates set before results** | Release thresholds are written into code before a run; a model that misses them is not shipped, and the result is still recorded in the research notes. | [Decision log](docs/north-star.md#8-決策紀錄與-backlog) |

## Key numbers

每個數字都附上樣本數、時間窗與評估方式。估價為統計推估，不是正式鑑價。

| Item | Result | Sample · window · protocol |
|---|---|---|
| Sales backfill | 15 quarters, ~1.3M rows | Quarterly releases incl. land, building and parking details; deduplicated across releases by county + record number |
| Building-level geocoding | 80,338 / 493,903 buildings | As of 2026-12-10, incl. rentals; running continuously |
| Resale valuation | 95% of estimates within **±15.7 萬元/坪**; 95% interval covers **95.0%** | 18,285 scored deals; four windows 2025-01-01 → 2026-12-10; temporal holdout |
| Spatial diagnostic (resale) | 95% within ±18.8 萬元/坪 (2 km blocks held out); ±19.0 spatio-temporal | 4,802 deals; window 2026-01-01 → 2026-06-10; cross-sectional, 5-fold 2 km blocks |
| Rent valuation | 95% within ±450 元/坪/月; 95% interval covers 94.1% | 4,613 scored leases; same windows and protocol |
| Presale valuation | 95% within ±22.6 萬元/坪; 95% interval covers 92.9% | 47,320 scored contracts; same windows; district level (presale records have no coordinates) |
| Interval calibration | 95% intervals; coverage gate 92–98% for every kind, overall and from 2026 on | Calibrated by a separate model frozen 271 days before the valuation date, on deals signed after its cut-off; run 2026-12-14 |
| Multi-turn question parsing | 31 / 39 turns fully correct | 2026-12-10 full golden set, single run, condition parsing only |

研究細節見 [單一模型](research/single_model.md) 與 [問答評測](evals/text_to_sql/RESULTS.md)。

## How a question flows

使用者在地圖上落釘，問「1500萬能涵蓋多少？」，接著再問「只看住宅大樓」。整段對話由 [`Conversation`](app/analysis_chat.py) 這張 LangGraph 圖處理：

1. **interpret**：把問題和目前的條件交給 LLM（透過 Pi CLI 呼叫 `gpt-6-luna`），得到一個 `Patch`，例如 `analysis=budget`、`budget_wan=1500`。沒提到的欄位是 `null`，代表沿用。座標不會送出去。
2. **merge**：程式把 `Patch` 併入對話狀態。第二句只改了 `building_types`，預算仍是 1500 萬；條件不夠時（例如估價卻沒給坪數）會先反問。
3. **query**：[`analysis_query`](app/analysis_query.py) 用參數化的 DuckDB SQL，查圖釘 1 公里內與所在行政區的成交。資料來自 release Parquet，以及這次操作讀到的已提交定位結果。
4. **respond**：用固定模板寫出答案，連同圖表資料和 Evidence 一起回傳。
5. **refuse**：LLM 判定為 `unsupported` 時，流程直接跳過 query，回覆拒答原因（`forecast`、`other_place`、`rent_trend`、`out_of_scope`）。

## By role

**Data Engineering**
- **可重跑、不覆寫的 ingestion：** [`download_lvr_sales`](scripts/download_lvr_sales.py) 檢查 ZIP 大小與 CRC；[`prepare_lvr_parquet`](scripts/prepare_lvr_parquet.py) 交叉比對表頭、Manifest 與 schema，不符就 fail closed。原始檔以 SHA-256 定址，寫入走 temp → fsync → replace；Parquet 依 release 分開並帶 lineage 欄位。
- **跨 release 去重：** 以「縣市 + 編號」分組，完全相同就合併，內容衝突就整組隔離並記帳（[`scripts/p0b_data.py`](scripts/p0b_data.py)）。release 清單釘在 git，離線 build 的 manifest 記下每個輸入的 SHA-256，輸出不覆寫。
- **長時間運行的 geocoding：** [門牌定位](scripts/geocode_moa_locations.py) 以棟為單位，寫入前確認點位落在門牌所屬的行政區。呼叫 API 前先提交 in-flight 標記與當日額度，當機重啟也不會重送請求；以 [systemd](systemd/) user unit 持續執行。
- **一致的讀取：** 地圖、圖表與問答在同一次操作讀同一份已提交的定位資料，以 `revision` 對齊。
- **dbt-duckdb：** [staging 模型](dbt/models/staging/) 與 source ↔ staging 的資料測試。

**Data Science**
- **評估協定：** 時間留出、2 km 區塊空間留出與時空留出；成交依公開日進入訓練；模型差距以鄉鎮市區為單位做分群 bootstrap，估 95% 區間。
- **防洩漏測試：** 把尚未公開的成交價格乘以 2，訓練出的模型必須一模一樣。
- **區間校準：** 用另一個停在估價日前 271 天的模型，只拿它截止之後才簽約的成交來校準，避免同一建案的成交讓區間看起來太準。
- **可追溯的研究紀錄：** 每份研究都寫明資料、排除條件、門檻與結果：[全臺成屋回測](research/national_resale_backtest.md)、[樹模型評估](research/tree_valuation.md)、[單一模型](research/single_model.md)、[逐點 kriging](research/point_kriging_poc.md)。

**ML Engineering**
- **一個模型、三個市場：** 成屋、預售與租金共用一組梯度提升樹，「類型」只是其中一個特徵。
- **訓練與服務分離：** 以 scikit-learn 訓練，發布時匯出成 JSON（版本是內容雜湊，檔案不覆寫）；服務端用 NumPy 與 Polars 走樹，不載入 pickle，並以測試確認匯出的樹與 scikit-learn 的預測一致。
- **發布閘門：** `verify` 產出協定結果；`publish` 只接受通過、而且區間水準與門檻都與程式一致的驗證檔。
- **自動降級：** 模型無法使用，或地點不在訓練範圍內時，改為列出相似成交。
- **模型登錄：** 落釘調查的模型線用本機 MLflow registry 管理 champion 的 promote 與 rollback。

**Agentic analytics**
- **結構化的 agent：** 以 typed patch、狀態合併、白名單分析與白名單圖表取代讓 LLM 自由寫 SQL。
- **評測：** [`evals/text_to_sql/`](evals/text_to_sql/) 用真實 LLM 評測自然語言 → patch；題庫本身的一致性（欄位、列舉值、合併後的狀態）由 [`tests/test_golden.py`](tests/test_golden.py) 在 CI 檢查。
- **用 agent 開發：** 這個 repo 以 Claude Code、Codex、Pi 等 coding agent 協作開發，規則寫在 [`AGENTS.md`](AGENTS.md)；agent 是否遵循專案規則也做了評測，見 [`evals/north_star/`](evals/north_star/RESULTS.md)。

## Reproduce

需要 Python 3.12 與 [uv](https://docs.astral.sh/uv/)。`data/` 不進 Git，測試只用合成 fixture。

```sh
uv run --locked --all-extras --with pytest python -m pytest -q tests   # synthetic test suite (needs the extras)
uv run --locked python -m scripts.run_lvr_pipeline                     # download the latest release → Parquet → dbt build
```

離線的「合成 ZIP → Parquet → dbt」流程在 [`tests/test_parquet_dbt_pipeline.py`](tests/test_parquet_dbt_pipeline.py)。[CI](.github/workflows/ci.yml) 在每次 push 與 PR 執行第一行，不需要任何 secret 或正式資料。

**合成資料試玩**（不需要正式資料或 API 金鑰）：

```sh
uv run --locked --extra p0b --with pytest python -m scripts.demo
```

終端機會印出兩個村里中心、支援的問句和本機網址。打開網址、把地圖移到村里中心附近即可試玩。試玩版的問句是 [`scripts/demo.py`](scripts/demo.py) 裡 `QUESTIONS` 的固定句子，條件解析不呼叫 LLM，但篩選、SQL、圖表與 Evidence 都是真的運算；試玩版不載入估價模型。

## Repo map

| Path | Contents |
|---|---|
| [`scripts/`](scripts/) | Ingestion, geocoding, model training and publishing CLIs |
| [`dbt/`](dbt/) | dbt-duckdb: `stg_lvr__{main,build,land,park}` and a mart |
| [`app/`](app/) | FastAPI service, LangGraph Q&A, deterministic analytics, MapLibre front end |
| [`research/`](research/) | Research reports and PoCs; summaries feed the north star |
| [`evals/`](evals/) | Q&A golden set and agent rule-following evals |
| [`docs/`](docs/) | [North Star](docs/north-star.md) (goals, architecture, milestones, decisions) and [Phase Path](docs/phase-path.md) |
| [`tests/`](tests/) | pytest on synthetic fixtures |

## Data and license

資料來源：內政部實價登錄、國土測繪中心村里界與 OSM 底圖（ODbL）。服務只綁定本機 loopback，因為成交明細含門牌。
