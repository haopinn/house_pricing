# 台灣房價時空分析：可追溯的地圖、估價與自然語言問答

[![CI](https://github.com/haopinn/house_pricing/actions/workflows/ci.yml/badge.svg)](https://github.com/haopinn/house_pricing/actions/workflows/ci.yml)

> **Can an AI agent reliably translate natural-language real estate questions into reproducible spatiotemporal analytics?**

這是一個個人專案。我從內政部實價登錄的原始 ZIP 開始，自建 ingestion、門牌定位、DuckDB／dbt 倉儲、估價模型與地圖問答服務。

核心設計是 **LLM 只負責聽懂問題，不計算任何數字**。所有數字都由程式產生，來源是參數化 SQL、確定性計算或通過驗證門檻的模型。每個答案附上 SQL、參數、樣本數 `n` 與資料範圍。

![落釘問答：圖釘 1 公里內的季度走勢、與行政區的比較，以及展開的 Analysis Evidence（SQL 與參數）](docs/screenshots/ask.png)

<sub>落釘後問「近一年走勢」：答案、季度圖表與 Analysis Evidence（SQL、參數、樣本數）。</sub>

![村里探索：成交密度群聚，選取的村里顯示年度筆數與單價中位數](docs/screenshots/explore.png)

<sub>選一個村里，看各年已定位成交的筆數與單價中位數；`n` 不足時顯示「樣本不足」。兩張截圖都是真實資料（2026-12-13），只顯示群聚彙總，不顯示逐筆成交。</sub>

![架構圖](docs/architecture.png)

<sub>圖的原始碼：[`docs/architecture.mmd`](docs/architecture.mmd)。含各節點狀態（已有／進行中／規劃）的完整目標架構見 [`docs/north-star.md`](docs/north-star.md)。</sub>

**名詞：** P0b 是目前的地圖服務。落釘是在地圖上放圖釘，問圖釘附近的行情。MOA 是門牌定位服務。NLSC 是國土測繪中心的村里界。Pi 是一個 CLI，服務透過它呼叫 LLM。

## 30 秒重點

| 設計 | 怎麼做 | 看哪裡 |
|---|---|---|
| **LLM 不算數字** | LLM 每輪只輸出一個 `Patch`，內容是「這句話要改哪些查詢條件」。`Patch` 是 Pydantic strict model，不接受多餘欄位，欄位只能是列舉值或有界數值。所以 prompt injection 最壞只能改到篩選條件。合併狀態、執行 SQL 和寫答案都由程式負責，答案用固定模板產生。 | [`app/analysis_chat.py`](app/analysis_chat.py) |
| **會拒答** | 程式強制三件事：圖釘不在本島就拒答；`n < 5` 不給中位數，`n < 20` 標示樣本不足；缺必要條件就反問。另外三類由 LLM 判斷，判斷後程式直接拒答，不執行查詢：預測未來、問圖釘以外的地點、要求輸出 SQL。 | [`app/analysis_query.py`](app/analysis_query.py) |
| **答案可追查** | 每個答案都能展開 Analysis Evidence：SQL 與參數、空間範圍、條件來源（本輪修改／沿用／預設）、`n`、資料新鮮度、模型版本與執行軌跡。離線 build 可用 manifest 的 SHA-256 重現。線上定位是持續更新的即時狀態，所以線上回答只能近似重現。 | [Phase Path](docs/phase-path.md#p0b-落釘多輪問答) |
| **Point-in-time** | 成交在「成交日 + 90 天」與「首次出現的季包季末」兩者較晚的日期才算公開。回測與區間校準只用估價日前已公開的資料。 | [單一模型](research/single_model.md) |
| **原始資料不可覆寫** | 原始 ZIP 以 SHA-256 定址，寫入時先寫暫存檔再替換。Parquet 依 release 分開存放。表頭和 schema 不符時 fail closed。 | [`scripts/`](scripts/) |
| **輸了也記錄** | Kriging 輸給較簡單的模型，所以沒有採用。樹模型的區間涵蓋率 85.3% 超出事先訂的 75–85%，所以當時也沒有上線。 | [決策紀錄](docs/north-star.md#8-決策紀錄與-backlog) |

## 關鍵數字

研究數字都附上樣本數、時間窗與評估協定。結果只代表該次設定，不是一般結論。

| 項目 | 結果 | 樣本／時間窗／協定 |
|---|---|---|
| 實價登錄買賣回補 | 15 季，約 1.3M 列 | 季包回補，含土地、建物、車位明細。跨 release 用「縣市 + 編號」去重：完全相同就合併，內容不同就整組剔除，並記錄 conflict 筆數 |
| 門牌定位（以棟為單位） | 80,338／493,903 棟（16.3%） | 2026-12-10，含租賃，仍在進行。「附近」統計只算已定位的成交 |
| 成屋估價 MAE | **5.15 萬元/坪**（舊線上模型 5.69） | n=17,397；四個時間窗（2025-01 至 2026-12-10）合併的時間留出。舊線上模型是前一版同類型樹模型（400 棵、資料未清理） |
| 成屋，含被排除的列 | 5.80（舊模型 6.16） | n=19,000；把測試列的離群值與特殊交易排除條件拿掉 |
| 成屋空間留出／時空留出 | 6.10／6.14（舊模型 6.40／6.79） | n=4,587；只用 2026-01-01 至 06-10 一個時間窗，2 km 區塊五折。和上兩列不是同一批樣本 |
| 租金估價 MAE | 141 元/坪/月（同區同屋型中位數 237） | n=4,377 |
| 預售估價 MAE | 7.71 萬元/坪（同區同屋型中位數 9.87） | n=47,320；預售屋沒有座標，只估到行政區水準 |
| 80% 區間涵蓋率 | 成屋 79.7%、租金 79.7%、預售 78.9% | 校準用另一個停在估價日前 271 天的模型，只採用截止後才簽約的成交 |
| 多輪問答的條件解析 | 合併狀態 17／17，每輪重猜條件 15／17；擴題後 31／39 | 單次執行；只驗條件解析，不驗端到端答案；題庫與提示詞由同一個 agent 撰寫，只能看方向 |

**已知限制：**
- 四個時間窗在開發時都看過，不是全新資料。
- 5.69 → 5.15 的進步來自三項同時改動：清理資料、樹從 400 棵加到 800 棵、合併三種類型。三項沒有分開量。
- 測試列也套用了離群值排除。測試列裡有訓練時見過的棟和建案，「沒見過的棟」的誤差沒有另外報。
- 有些縣市的區間涵蓋率低於 75%，例如成屋在嘉義縣只有 52%。回答只在測試不足 100 筆的縣市加註。
- 空間區塊沒有加緩衝帶。問答題庫很小。

詳見 [單一模型](research/single_model.md#限制) 與 [問答評測](evals/text_to_sql/RESULTS.md)。

## 一個問題怎麼走

使用者在地圖上落釘，問「1500萬能涵蓋多少？」，接著問「只看住宅大樓」。流程由 [`Conversation`](app/analysis_chat.py) 這個 LangGraph 圖執行。

1. **interpret**：把問題和目前條件送給 LLM（透過 Pi CLI 呼叫 `gpt-6-luna`）。LLM 回傳 `Patch`，例如 `analysis=budget`、`budget_wan=1500`；沒提到的欄位填 `null`，代表沿用。座標不會送出。
2. **merge**：程式把 `Patch` 合進對話狀態。第二輪只改 `building_types`，預算維持 1500 萬。缺必要條件時（例如估價沒給坪數）會反問。
3. **query**：[`analysis_query`](app/analysis_query.py) 用參數化 DuckDB SQL 查圖釘 1 公里內與所在行政區的成交。資料來自 release Parquet 和當次讀取的已提交定位結果。
4. **respond**：用固定模板寫答案，同時回傳圖表資料與 Evidence。
5. **拒答**：LLM 判定 `intent=unsupported` 時，流程跳過 query，直接回覆拒答原因。原因分四類：`forecast`、`other_place`、`rent_trend`、`out_of_scope`。這一步靠 LLM 分類，題庫裡的拒答題只有 5 題。

## 按職能看

**Data Engineering**
- [`download_lvr_sales`](scripts/download_lvr_sales.py) → [`prepare_lvr_parquet`](scripts/prepare_lvr_parquet.py)：檢查 ZIP 大小與 CRC，並交叉比對表頭、Manifest 和 schema。檔案以 SHA-256 定址，寫入流程是 temp → fsync → replace。Parquet 帶 lineage 欄位。
- 跨 release 去重與 conflict 記帳：[`scripts/p0b_data.py`](scripts/p0b_data.py)。16 個 release 的清單釘在 git，離線 build 的 manifest 帶 SHA-256，輸出不可覆寫。
- [門牌定位](scripts/geocode_moa_locations.py)以棟為單位，寫入前檢查點位是否落在該門牌的行政區。打 API 前先 commit in-flight 標記與當日額度，所以當機重啟不會重送請求。長跑方式見 [`systemd/`](systemd/)。
- 線上服務每次操作讀取一次已提交的定位結果。`revision` 讓同一次操作的地圖、圖表與問答對齊，它是單一 process 內的版本標記，不是跨重啟的版本號。
- **缺口**：[dbt](dbt/) 目前只建單一 release 的 staging，還沒接上服務或訓練。清理與去重在 Python 裡有三份實作，規則不一致。還沒做的有：統一的 `int_transactions`、geocode precision level、release DQ 摘要、可逐位元重現線上回答的版本化。排程只用 scripts + systemd。

**Data Science**
- 建模順序是 baseline → Ridge → 樹模型，依序比較；空間方法另做 kriging PoC。評估協定包含時間留出、2 km 區塊空間留出和時空留出，並用鄉鎮市區分群 bootstrap 估差距的 95% 區間。有一個防洩漏測試：把未公開成交的價格乘 2，訓練出的模型必須完全相同。
- 每份研究都寫明資料、排除條件、門檻和限制：[全臺成屋回測](research/national_resale_backtest.md)、[樹模型評估](research/tree_valuation.md)、[單一模型](research/single_model.md)、[逐點 kriging](research/point_kriging_poc.md)。

**ML Engineering**
- 訓練用 scikit-learn。`verify` 和 `publish` 是手動執行的 CLI。發布時模型匯出成 JSON，版本是內容雜湊，檔案不可覆寫。線上只用 numpy 推論，不載入 pickle，並有測試確認 JSON 與 sklearn 的預測一致。
- 問答的估價用 `--hedonic` 載入這份 JSON。模型有問題或不在支援範圍時，退回只列相似成交。這條線沒有 registry 和監測，rollback 就是換一份 JSON 再重啟。
- 落釘調查是另一條模型線，只涵蓋雙北，用本機 MLflow registry 管理 champion 的 promote 與 rollback。這條線的監測只記錄流量，不代表準確度。

**Agentic analytics**
- 用 typed patch、狀態合併和白名單分析，取代讓 LLM 自由寫 SQL。評測題庫見 [`evals/text_to_sql/`](evals/text_to_sql/)，測的是自然語言 → patch。真的呼叫 LLM 的評測不進 CI；題庫本身的一致性（欄位、列舉值、合併後的狀態）由 [`tests/test_golden.py`](tests/test_golden.py) 在 CI 檢查。
- 開發時使用 coding agents（Claude Code、Codex、Pi），規則寫在 [`AGENTS.md`](AGENTS.md)。我量過「agent 有沒有讀專案規則」對行為的影響，見 [`evals/north_star/`](evals/north_star/RESULTS.md)。

## 重現

需要 Python 3.12 與 [uv](https://docs.astral.sh/uv/)。`data/` 不進 Git，測試只用合成 fixture。

```sh
uv run --locked --all-extras --with pytest python -m pytest -q tests   # 合成資料測試（需要 extras：numpy、geopandas、sklearn）
uv run --locked python -m scripts.run_lvr_pipeline                     # 連外下載最新 release → Parquet → dbt build
```

離線的「合成 ZIP → Parquet → dbt」流程在 [`tests/test_parquet_dbt_pipeline.py`](tests/test_parquet_dbt_pipeline.py)。[CI](.github/workflows/ci.yml) 在每次 push 與 PR 跑上面第一行，不需要任何 secret 或正式資料。

**合成資料試玩**（不需要正式資料或 API 金鑰）：

```sh
uv run --locked --extra p0b --with pytest python -m scripts.demo
```

終端機會印出兩個村里中心、可以問的 6 句問題，以及 uvicorn 的 `http://127.0.0.1:<port>`。打開網址，把地圖移到村里中心附近。問答只支援 [`scripts/demo.py`](scripts/demo.py) 裡 `QUESTIONS` 的 6 句固定問句，條件解析是固定結果、不呼叫 LLM，但篩選、SQL、圖表與 Evidence 都是真的。試玩版沒有載入估價模型。

## Repo 地圖

| 路徑 | 內容 |
|---|---|
| [`scripts/`](scripts/) | ingestion、geocoding、模型訓練與發布 CLI |
| [`dbt/`](dbt/) | dbt-duckdb：`stg_lvr__{main,build,land,park}` 與 mart |
| [`app/`](app/) | FastAPI 服務、LangGraph 問答、確定性分析查詢、MapLibre 前端 |
| [`research/`](research/) | 研究報告與 PoC，結論摘要回寫到 north-star |
| [`evals/`](evals/) | 自然語言問答題庫、agent 規則遵循評測 |
| [`docs/`](docs/) | [North Star](docs/north-star.md)（目標、架構、里程碑、決策紀錄）、[Phase Path](docs/phase-path.md) |
| [`tests/`](tests/) | pytest，合成 fixture |

## 資料與授權

資料來源包含內政部實價登錄、國土測繪中心村里界與 OSM 底圖（ODbL）。估價結果是統計推估，不是正式鑑價。服務只綁定本機 loopback，因為明細含門牌。
