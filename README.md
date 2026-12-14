# 台灣房價時空分析：可追溯的地圖、估價與自然語言問答

[![CI](https://github.com/haopinn/house_pricing/actions/workflows/ci.yml/badge.svg)](https://github.com/haopinn/house_pricing/actions/workflows/ci.yml)

> **Can an AI agent reliably translate natural-language real estate questions into reproducible spatiotemporal analytics?**

一個從零打造的個人專案：從內政部實價登錄的原始 ZIP 開始，一路做到門牌定位、DuckDB／dbt 倉儲、估價模型，以及可以用自然語言提問的地圖服務。

核心原則是 **LLM 只負責理解問題，從不計算數字**。畫面上的數字來自參數化 SQL、確定性計算或模型推估：估價模型要先通過事先訂好的門檻才上線；估價旁的變數效果（線性迴歸係數）與租金報酬率（兩個估價相除）沒有另外驗證。每個查詢結果都附上 SQL、參數、樣本數 `n` 與資料範圍，可以逐一追查。

![落釘問答出圖：附近與行政區的年度走勢、追問「改成每季」、跨縣市各行政區的年化漲幅與毛租金報酬率散點，最後展開 Analysis Evidence 的 SQL](docs/screenshots/pin-charts.gif)

<sub>落釘後用自然語言要圖，追問時沿用前一輪條件；跨區散點列出納入與未納入的行政區。真實資料與真實 LLM 解析（2026-12-14），每題等待 LLM 的約 8 秒已剪成 1 秒。</sub>

![村里探索：成交密度群聚，選取的村里顯示年度筆數與單價中位數](docs/screenshots/explore.png)

<sub>點選村里，看各年已定位成交的筆數與單價中位數。真實資料（2026-12-13）；截圖時關閉了「成交點」圖層，只顯示群聚彙總。服務預設會顯示成交點，點開的明細含門牌，所以只綁定本機。</sub>

![架構圖](docs/architecture.png)

<sub>原始碼在 [`docs/architecture.mmd`](docs/architecture.mmd)；完整的目標架構與里程碑見 [`docs/north-star.md`](docs/north-star.md)。</sub>

**名詞：** P0b 是目前的地圖服務；「落釘」是在地圖上放一根圖釘，查詢附近的行情；MOA 是門牌定位服務；NLSC 是國土測繪中心的村里界；Pi 是服務用來呼叫 LLM 的 CLI。

## Highlights

| Design | How | Where |
|---|---|---|
| **The LLM never computes numbers** | Each turn the LLM returns only a `Patch`: the query fields this sentence changes. `Patch` is a strict Pydantic model with enum or bounded fields and no extra keys, so a prompt injection can at most change these typed fields (filters, analysis, data kind, chart spec). Chart formulas are parsed into a small fixed tree and never reach SQL as text. Program code merges state, runs SQL and writes the answer from templates. | [`app/analysis_chat.py`](app/analysis_chat.py) |
| **Refuses when it should** | Code enforces: pins off the main island are refused, `n < 5` gives no median, `n < 20` is flagged, missing inputs trigger a follow-up question. Forecasts, other places and requests for raw SQL are classified as unsupported and answered without running a query. | [`app/analysis_query.py`](app/analysis_query.py) |
| **Every answer is traceable** | Each query answer expands into Analysis Evidence: SQL and parameters, spatial scope, where each filter came from (this turn / carried over / default), `n`, data freshness, model version and an execution trace. Offline builds record the SHA-256 of each release ZIP and of the village boundaries; geocoding state is read live and is not versioned (see [Rerun and versions](#rerun-and-versions)). | [Phase Path](docs/phase-path.md#p0b-落釘多輪問答) |
| **Whitelisted charts** | The LLM fills only a typed `Patch.chart`; `create_chart` draws line, bar, histogram and scatter charts from the same parameterized query as the answer. Follow-ups edit the chart ("改成每季"), and a district-level scatter compares annualized price growth with gross rental yield across neighbouring counties, listing the districts left out and why. | [`app/charts.py`](app/charts.py) · [`app/chart_regions.py`](app/chart_regions.py) |
| **Point-in-time evaluation** | A deal counts as public on the later of its deal date + 90 days and the end of the quarter its release first appeared. Temporal backtests and interval calibration use only deals public before the valuation date. | [Single model](research/single_model.md) |
| **Immutable raw data** | Raw ZIPs are stored by SHA-256 and written via temp file + replace; Parquet is partitioned by release; a header or schema mismatch fails closed. | [`scripts/`](scripts/) |
| **Gates set before results** | Release thresholds are written into code before a run; a model that misses them is not shipped, and the result is still recorded in the research notes. | [Decision log](docs/north-star.md#8-決策紀錄與-backlog) |

## Key numbers

每個數字都附上樣本數、時間窗與評估方式。估價為統計推估，不是正式鑑價。

| Item | Result | Sample · window · protocol |
|---|---|---|
| Sales backfill | 15 quarters (112S1–115S3): 1,307,345 main rows before dedup; plus 2017–2022 history (106S1–111S4) | Quarterly releases incl. land, building and parking details. The service merges identical records across releases and drops conflicting groups (county + record number) |
| Building-level geocoding | 80,338 / 493,903 buildings | As of 2026-12-10, incl. rentals; running continuously |
| Resale valuation | Mean error **13.8%** (MAPE); 95% interval covers **95.0%** | 18,320 scored deals; four windows 2025-01-01 → 2026-12-10; temporal holdout |
| Why location data matters (resale) | MAPE **55.8%** with house attributes only (linear regression, no location) → **13.8%** adding district and geocoded coordinates (this model) | Same test deals and protocol (18,320 deals with every attribute) |
| Spatial diagnostic (resale) | MAPE 15.9% (2 km blocks held out); 16.0% spatio-temporal | 4,813 deals; window 2026-01-01 → 2026-06-10; cross-sectional, 5-fold 2 km blocks |
| Rent valuation | Mean error 14.2% (MAPE); 95% interval covers 94.0% | 4,617 scored leases; same windows and protocol |
| Presale valuation | Mean error 13.6% (MAPE); 95% interval covers 92.8% | 47,320 scored contracts; same windows; district level (presale records have no coordinates) |
| Interval calibration | 95% intervals; coverage gate 92–98% for every kind, overall and from 2026 on | Calibrated by a separate model frozen 271 days before the valuation date, on deals signed after its cut-off; run 2026-12-14 |
| Multi-turn question parsing | 31 / 39 turns fully correct | 2026-12-10 golden set, single run, condition parsing only. The golden set and the prompt were written by the same agent; 6 failed turns share one cause that was fixed in the prompt, but the full set was not rerun; 2 turns remain unfixed |

MAPE 是「|估價 − 成交價| ÷ 成交價」的平均。估價數字來自 2026-12-14 用同一套方法重跑的驗證，上線模型不變。研究細節與比較基準見 [單一模型](research/single_model.md) 與 [問答評測](evals/text_to_sql/RESULTS.md)。

## Known limits

- **時間窗在開發中都看過：** 四個驗證時間窗在開發過程中都看過，不是全新資料；校準規則只在 2025 年兩窗上選，2026 年兩窗另外當門檻。下一季（115S4）公布後應再驗一次。
- **合併過關不代表每個縣市過關：** 測試滿 100 筆、95% 區間涵蓋率低於 92% 的縣市有：租金 桃園市 91.83%、臺中市 90.11%；預售 嘉義縣 90.30%、基隆市 89.05%、屏東縣 85.78%、新北市 91.96%、臺中市 91.59%、臺南市 90.92%、高雄市 90.29%。估價回答只在測試不足 100 筆的縣市加註。
- **只算已定位的成交：** 附近統計與成屋估價只用有座標的成交；門牌定位目前約 16.3% 的棟（80,338 / 493,903，2026-12-10），預售只到行政區。
- **測試前先篩選：** 驗證排除特殊交易與離群值（超過同區同屋型中位數 3 倍或不到 1/3）。成屋含被排除的列共 20,040 筆，MAPE 18.0%。
- **位置的效果與模型類別混在一起：** 「只用房屋屬性」是線性迴歸，本模型是梯度提升樹，兩者的差距同時包含模型類別與位置資訊，沒有分開量。
- **沒有量建案層級的泛化：** 沒有分開「同建案見過／沒見過」的誤差。
- **問答評測很小：** 31 / 39 是單次執行，題庫與提示詞由同一個 agent 撰寫，只能看方向。

## How a question flows

使用者在地圖上落釘，問「1500萬能涵蓋多少？」，接著再問「只看住宅大樓」。整段對話由 [`Conversation`](app/analysis_chat.py) 這張 LangGraph 圖處理：

1. **interpret**：把問題和目前的條件交給 LLM（透過 Pi CLI 呼叫 `gpt-6-luna`），得到一個 `Patch`，例如 `analysis=budget`、`budget_wan=1500`。沒提到的欄位是 `null`，代表沿用。座標不會送出去。
2. **merge**：程式把 `Patch` 併入對話狀態。第二句只改了 `building_types`，預算仍是 1500 萬；條件不夠時（例如估價卻沒給坪數）會先反問。
3. **query**：[`analysis_query`](app/analysis_query.py) 用參數化的 DuckDB SQL，查圖釘 1 公里內與所在行政區的成交。資料來自 release Parquet，以及這次操作讀到的已提交定位結果。
4. **respond**：用固定模板寫出答案，連同圖表資料和 Evidence 一起回傳。
5. **refuse**：LLM 判定為 `unsupported` 時，流程直接跳過 query，回覆拒答原因（`forecast`、`other_place`、`rent_trend`、`out_of_scope`）。

<details>
<summary>三輪實際輸出（合成資料試玩，固定解析）</summary>

試玩版用 [`scripts/demo.py`](scripts/demo.py) 的固定解析代替 LLM；真實服務由 LLM 產生同樣格式的 `Patch`。下面只列非 null 的欄位，其餘是 null，代表沿用。合併、SQL 與回答都是真的運算。

1. 「1500萬能涵蓋多少？」

   ```json
   {"intent": "query", "analysis": "budget", "budget_wan": 1500}
   ```

   合併後：分析與預算是本輪修改；成屋、自 2017 年起、全部屋型、半徑 1 公里都是預設。回答：「1,500 萬元以內的成交占比：圖釘 1 公里內有座標的成交 56%（樣本不足），臺北市中正區 樣本不足（4 筆）。」

2. 「只看住宅大樓」

   ```json
   {"intent": "query", "building_types": ["highrise"]}
   ```

   Evidence 把屋型標為「本輪修改」，分析與預算標為「沿用」。SQL 參數：`{"types": ["highrise"], "radius_m": 1000, "start": "2017-01-01", "end": "2026-12-10", "county": "臺北市", "town": "中正區", "kind": "resale"}`。回答：「1,500 萬元以內的成交占比：圖釘 1 公里內有座標的成交 43%（樣本不足），臺北市中正區 樣本不足（2 筆）。」

3. 「未來 5–10 年哪些區域看漲，值得投資？」

   ```json
   {"intent": "unsupported", "reason": "forecast"}
   ```

   不執行查詢，Generated SQL 為空。回答：「只提供歷史成交統計，不預測未來價格。」

</details>

## Which model serves what

| Endpoint | 用途 | 模型與載入方式 | 區間 | 版本與回滾 | 監測 |
|---|---|---|---|---|---|
| `/api/ask` | 落釘問答（含估價） | 單一樹模型 JSON，啟動時以 `--hedonic` 指定檔案 | 95%，各縣市寬度 | 版本是內容雜湊、檔案不覆寫；回滾是用前一版檔案重啟 | 無 |
| `/api/pin-overview` | 落釘年度均價圖 | 不用模型：SQL 平均與重抽樣信賴區間 | 95% 信賴區間 | — | — |
| `/api/pin-investigation` | 雙北落釘調查（保留的舊功能） | `--pin-model` 指定檔案，或 `--pin-registry` 讀本機 MLflow champion | 80% | MLflow 的 promote 與 rollback | 只記服務流量（筆數、區間寬度、耗時），不是準確度 |

## By role

**Data Engineering**
- **可重跑、不覆寫的 ingestion：** [`download_lvr_sales`](scripts/download_lvr_sales.py) 檢查 ZIP 大小與 CRC；[`prepare_lvr_parquet`](scripts/prepare_lvr_parquet.py) 交叉比對表頭、Manifest 與 schema，不符就 fail closed。原始檔以 SHA-256 定址，寫入走 temp → fsync → replace；Parquet 依 release 分開並帶 lineage 欄位。
- **跨 release 去重：** 以「縣市 + 編號」分組，完全相同就合併，內容衝突就整組排除，manifest 記下排除的組數與列數（[`scripts/p0b_data.py`](scripts/p0b_data.py)）。release 清單釘在 git；離線 build 的 manifest 記下各季包與村里界的 SHA-256（定位狀態不在其中），輸出不覆寫。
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
- **模型登錄（另一條線）：** 雙北落釘調查（`/api/pin-investigation`）的模型用本機 MLflow registry 管理 champion 的 promote 與 rollback；問答估價的單一模型不經過 registry，見 [Which model serves what](#which-model-serves-what)。

**Agentic analytics**
- **結構化的 agent：** 以 typed patch、狀態合併、白名單分析與白名單圖表取代讓 LLM 自由寫 SQL。
- **評測：** [`evals/text_to_sql/`](evals/text_to_sql/) 用真實 LLM 評測自然語言 → patch；題庫本身的一致性（欄位、列舉值、合併後的狀態）由 [`tests/test_golden.py`](tests/test_golden.py) 在 CI 檢查。
- **用 agent 開發：** 這個 repo 以 Claude Code、Codex、Pi 等 coding agent 協作開發，規則寫在 [`AGENTS.md`](AGENTS.md)；agent 是否遵循專案規則也做了評測，見 [`evals/north_star/`](evals/north_star/RESULTS.md)。

## Rerun and versions

明天重跑，哪些會變：

| 輸入 | 怎麼定版 | 重跑會變嗎 |
|---|---|---|
| 買賣與租金季包 | release 清單釘在 git（[`scripts/moa_location_releases.txt`](scripts/moa_location_releases.txt)），ZIP 以 SHA-256 定址 | 不會 |
| 預售登錄與「首次公開」日期 | 讀磁碟上全部已驗證的季包 ZIP | 下載新季包後會變 |
| 門牌定位 | MOA SQLite 持續寫入，降級時原地改寫，沒有快照 | 會 |
| `revision` | 這次讀到的內容加上服務行程識別 | 服務重啟就變；它是快取識別，不是資料版本 |
| 估價模型 | JSON 檔，版本是內容雜湊，不覆寫 | 不會（但 `publish` 會用當下資料重訓） |

所以目前只能辨識一個答案用了哪些季包與哪個模型檔，無法逐位還原昨天的答案。

## Reproduce

需要 Python 3.12 與 [uv](https://docs.astral.sh/uv/)。`data/` 不進 Git，測試只用合成 fixture。

```sh
uv run --locked --all-extras --with pytest python -m pytest -q tests   # synthetic test suite (needs the extras)
uv run --locked python -m scripts.run_lvr_pipeline                     # download the latest release → Parquet → dbt build
```

離線的「合成 ZIP → Parquet → dbt」流程在 [`tests/test_parquet_dbt_pipeline.py`](tests/test_parquet_dbt_pipeline.py)。[CI](.github/workflows/ci.yml) 在 push 到 main 與每個 PR 時執行第一行，不需要任何 secret 或正式資料。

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

資料來源：內政部實價登錄、國土測繪中心村里界與 OSM 底圖（ODbL）。服務只綁定本機 loopback，因為成交明細含門牌。程式碼以 MIT 授權（見 [LICENSE](LICENSE)）；資料依各來源的授權。
