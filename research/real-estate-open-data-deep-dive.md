# 台灣房地產與商圈情報：開放資料深度探索

## 結論摘要

這個 side project 有真實的資料工程與分析問題，但 MVP 不宜定義成「房地產與商圈情報平台」：房價估值、租金估值與展店選址是不同產品，五種資料源全接、每種模型都做一點，容易變成淺層展示。

建議先做一條窄主線：

> **針對一個行政區、一種屋型，呈現近期成交可比案例與價格區間，並說明區間有多少資料支撐。**

這是公開成交紀錄的參考區間，不是鑑價，也不保證特定房屋的真正市價。產品的可信度來自資料更新、修訂追蹤、品質量測與透明限制，而非單一模型分數或漂亮介面。

## 1. 產品假設與範圍

- **主要問題：**正在看房的人，如何找出同區、同屋型、條件相近的成交案例，並理解一個合理的參考價格範圍？
- **MVP 範圍：**一個行政區 × 一種屋型；先以買賣成交資料建立可比案例和 baseline。區域應優先由 3–5 位近期看房者的實際需求決定，不必先承諾全台涵蓋。
- **使用者輸出：**價格區間、可比筆數、最近成交時間、主要比較條件、資料缺漏與低可信度原因。
- **非目標：**保證成交價、即時行情、全台通用估價、租金模型和商圈選址同時上線。

## 2. 資料源盤點

| 資料源 | MVP 優先度 | 能做什麼 | 頻率／限制與注意事項 |
|---|---:|---|---|
| [內政部實價登錄買賣批次資料](https://data.gov.tw/dataset/25119)；[資料供應系統](https://plvr.land.moi.gov.tw/Download/) | 必須 | 建立交易可比案例與價格基準 | 官方供應系統說明批次是靜態資料，每月 1、11、21 日發布；實際最新狀態以查詢服務網為準。官方頁面公告自 2025-08-01 起新增異動資料供應服務，但要先確認使用資格、取得方式與格式。批次資料包含 `MANIFEST` 和 `schema-main`、`schema-build`、`schema-land`、`schema-park` 等結構，不應假設是一個永遠不變的平面 CSV。 |
| [實價登錄租賃批次資料](https://data.gov.tw/dataset/25118) | 延後 | 另做租金參考或租售比較 | 租賃和買賣是不同的 target、樣本與評估問題；不建議併入第一版房價模型。 |
| [村里戶數、單一年齡人口](https://data.gov.tw/dataset/77132) | 延後 | 為區域加上人口與年齡結構背景 | 自民國 107 年起按月提供村里統計。人口不是人流、實際居住人口或消費能力的完整替代指標；優先用行政區代碼連接，避免只靠行政區名稱。 |
| [商業登記基本資料 API](https://data.gov.tw/dataset/44710)；[商工 API 文件](https://data.gcis.nat.gov.tw/resources/swagger/) | 選址產品再用 | 商家分布、業態或登記狀態的粗略指標 | 資料集標示不定期更新；API 介接可能需要依官方指引申請。登記地址／狀態不等於現場有營業、持續營業或有人流，不能直接當成商圈熱度 ground truth。 |
| [捷運車站資料](https://data.gov.tw/dataset/73233) | 延後 | 作為地理區域特徵或可比條件 | 站點直線距離不等於步行時間、轉乘便利性或實際可達性；若要宣稱步行便利，還要有路網與可達性計算。 |
| [國土利用現況座標查詢](https://data.gov.tw/dataset/168062)；[國土測繪圖資服務說明](https://maps.nlsc.gov.tw/S09SOA/pro/intro.jsp) | 暫不納入 | 後續補充土地現況或地圖套疊 | **國土利用現況不等於都市計畫／土地使用分區。**座標屬性查詢或 WMS 套疊不等於可下載、快取、重散布完整圖資；完整圖資與加值用途須另外核對取得方式及授權。 |

### 地址與位置精度

內政部查詢網站說明自 2021-07-01 起提供完整門牌查詢，但地圖標示位置是區位示意，不代表交易標的精確位置。[官方常見問題](https://lvr.land.moi.gov.tw/jsp/qa.jsp) 在實際批次資料中仍要先檢查當期地址欄位與精度，再決定能否 geocode；不能只因查詢網站可查完整門牌，就假設每個下載檔都能產生精確座標。

若使用地址正規化或 geocoding，應記錄可定位率、精確匹配率、模糊匹配率與失敗原因；公開展示以區域彙總為主，不要把每筆交易呈現為精確門牌點。

## 3. 資料工程與 DQ 設計

### 建議管線

1. **Ingest：**依官方發布節奏抓取批次；每個來源保留原始檔、批次／發布時間、下載時間、檔案 checksum 與 schema 版本。
2. **Bronze：**原始檔唯讀保存，不直接覆寫舊批次。
3. **Stage / Silver：**按官方 schema 解析主表、建物、土地、車位資料；統一型別、單位、日期格式與行政區代碼。
4. **DQ / Quarantine：**schema 改變、必要欄位缺漏、異常數值、無法連接的明細先隔離並記錄，不默默丟棄或讓壞資料進 Mart。
5. **Mart：**產出可比案例、區域摘要與模型訓練資料；公開 dashboard 顯示資料截止日期及品質摘要。
6. **Reconciliation：**可使用官方異動資料時，以它補足修訂追蹤；否則比對新舊批次並分類為新增、欄位變更、未再出現。單次批次差異不應直接等同正式撤銷。

### 第一版應留下的 DQ 指標

- schema 欄位新增、移除、改名與型別變動。
- 每批筆數與必要欄位缺漏率變化。
- 重複紀錄、主表與建物／土地／車位明細連接率。
- 成交日期、面積、總價等欄位的格式與合理範圍檢查。
- 地址正規化與 geocoding 的成功、模糊匹配、失敗比例（分母只算可處理的地址）。
- 新舊批次新增、變更、未再出現筆數及比例。
- 車位存在與面積／價格拆分等欄位的矛盾或不可比較案例。

### 模型與評估

- **Baseline：**同區 × 同屋型 × 粗略面積級距的近期成交中位數／分位數。
- **進階模型：**先試可解釋的 hedonic model，再看 tree-based 模型是否有明確增益。不要在沒有可靠拆分車位影響前，把含車位總價直接除以總面積當成乾淨單價。
- **切分：**按成交時間做 train/test，使用較早資料預測較晚資料，避免隨機切分造成時間洩漏。
- **評估：**和 baseline 比較 MAE 或中位絕對誤差，並回測預測區間涵蓋率。若提供「可信度」，以樣本數、資料新鮮度、可比程度、缺漏與區間寬度解釋；不要把未校準分數包裝成機率。
- **限制揭露：**實價登錄缺乏裝潢、屋況、景觀等完整條件，部分交易和車位組成也可能難以比較；結果是資料參考，不是正式鑑價。

LLM／Agent 不必是 MVP 主角。若備註欄確實存在有價值的自由文字分類，再抽樣人工標註、量 precision/recall，並允許模型 abstain／隔離；不要讓模型輸出直接改寫交易事實。

## 4. 「商圈情報」是另一條產品線

若日後改做展店選址，可以結合商業登記、人口統計、捷運與土地資訊，但應命名為「公開資料代理指標下的候選區比較」，不要直接宣稱預測真實人流或營收。商業登記可能與實際店址、營業狀態不一致；人口統計不是人流；站點距離也不等於步行可達性。每個指標都要標出來源、更新頻率與 proxy 限制。

## 5. 授權與公開展示

政府資料開放平台資料集可能標示《政府資料開放授權條款－第 1 版》，但實際下載端仍可能有供應系統的授權、申請或使用規則。應以實際取得的檔案與提供機關條款為準，尤其在公開原始資料、轉散布、商業加值或快取地圖服務前再核對一次。[政府資料開放授權條款](https://data.gov.tw/license) · [內政部實價登錄資料供應系統](https://plvr.land.moi.gov.tw/Download/)

## 6. MVP 驗收與「反玩具」證據

- 找 3–5 位近期看房者，觀察可比案例與價格區間是否幫助他們做出更好的問題或價格判斷；不要只用「做完了」當成功指標。
- 排程跑過數週及多個資料發布批次，保存 schema 變動、修訂、地址問題與 DQ 指標紀錄。
- 留下時間切分 backtest、baseline 對照、預測區間涵蓋率與失敗案例分析。
- 在畫面標出資料截止日期、樣本數與限制，不讓使用者誤認為即時行情或鑑價保證。

## 7. Tech stack 評估：Python + DuckDB + Parquet + dbt + Pi

### 判斷

**值得現在用，但不需要把五個名字都變成 production dependency。**對單人開發，這組合足以做出可重跑、有測試、有歷史批次的 MVP。建議核心先落在 **Python + Parquet + DuckDB**，當轉換層與測試變得有多個模型時加入 **dbt-duckdb**；**Pi 是可選的開發／Agent 介面，不是 ingestion 或排程的必要元件**。

| 元件 | 現在的建議 | 何時擴充 |
|---|---|---|
| Python | 現在使用：下載、解析、schema 檢查、批次比對、geocoding 呼叫與簡單評估。 | 當下載可靠性、併發或多來源協調明確成為瓶頸，再改造 ingestion。 |
| Parquet | 現在使用：保存不可變的標準化批次／分析輸出，方便壓縮、攜帶與重跑。原始供應檔可原樣保存。 | 資料量或多人協作變大時，再考慮物件儲存與表格式。 |
| DuckDB | 現在使用：本機分析、join、批次差異與 dashboard 查詢；可直接查 Parquet。 | 只有在多人同時寫入、服務併發或部署限制明確出現時，再評估 PostgreSQL 等 serving DB。 |
| dbt + dbt-duckdb | **可以早點加入，但要讓它承擔有意義的轉換與測試。**適合把 staging、silver、mart 與依賴關係寫成可重跑 SQL；加上 unique、not-null、accepted-values、relationships 等測試。 | 模型仍只有一兩個、轉換每天改且沒有穩定契約時，可先用 Python/DuckDB；當模型數與重跑需求增加即加入 dbt。 |
| Pi | 暫時當開發者的 coding／分析助手；不放在排程關鍵路徑，不讓 Agent 自行覆寫 canonical data。 | 只有在具體 Agent 任務成立（例如分類 geocoding 失敗原因、產生可審核的 DQ 摘要）且有 fixtures、人工覆核與評估集後，再接 runtime。 |
| 排程 | 起步用單一可重跑命令加 OS scheduler／CI schedule 即可，記錄成功、失敗與批次 ID。 | 有 backfill、依賴、重試、告警與多條 pipeline 管理需求時，再選 Dagster／Airflow。 |
| DQ / ML / API / UI | 初期 Python 檢查 + dbt tests；模型先用 scikit-learn 或簡單分位數 baseline；需要給人試用時再做 Streamlit。 | 先有實際需求或流量，再考慮 Soda/Great Expectations、MLflow、FastAPI、Postgres、React 等。 |

DuckDB 官方文件支援直接讀寫 Parquet；`dbt-duckdb` 是 DuckDB 的 dbt adapter，能把 dbt 模型轉換流程接到 DuckDB。dbt data tests 是回傳失敗資料列的 SQL assertion，適合把資料契約轉為自動檢查。[DuckDB Parquet](https://duckdb.org/docs/data/parquet) · [dbt DuckDB setup](https://docs.getdbt.com/docs/local/connect-data-platform/duckdb-setup) · [dbt-duckdb](https://github.com/duckdb/dbt-duckdb) · [dbt data tests](https://docs.getdbt.com/docs/build/data-tests)

### 最小可行架構

```text
官方批次來源
   ↓ Python ingest（保存來源檔、批次 metadata、checksum）
不可變 raw snapshots（保留官方原檔）+ Parquet 標準化資料
   ↓ DuckDB + dbt-duckdb（型別整理、批次差異、DQ tests、marts）
分析結果 / Parquet exports
   ↓ Streamlit 或簡單報表（有使用者需要時再加）
```

第一階段先不要上 Kafka、Kubernetes、Spark、Airflow、PostgreSQL、MLflow 或 Agent observability。它們不是不能用，而是目前沒有已證明的吞吐、協作、服務或模型追蹤需求。若後續真的出現瓶頸，將「何時擴充、瓶頸證據、遷移成本」寫成工程決策紀錄，比一開始堆滿基礎設施更有說服力。

**建議開工順序：**先完成一個來源的版本化下載與重跑，再做地址／交易 DQ 和 baseline；確定模型輸出能回答真實問題後再做 UI；最後才評估 Agent。這樣既能展示 DE 深度，又不會讓 side project 被 infra 或 Agent 框架拖慢。

## 參考來源

### 台灣開放資料與官方服務

- [內政部不動產成交案件實際資訊資料供應系統](https://plvr.land.moi.gov.tw/Download/)
- [實價登錄買賣批次資料](https://data.gov.tw/dataset/25119) · [租賃批次資料](https://data.gov.tw/dataset/25118)
- [內政部實價登錄常見問題](https://lvr.land.moi.gov.tw/jsp/qa.jsp)
- [商業登記基本資料－應用一](https://data.gov.tw/dataset/44710) · [商工行政資料 API 文件](https://data.gcis.nat.gov.tw/resources/swagger/)
- [村里戶數、單一年齡人口](https://data.gov.tw/dataset/77132)
- [捷運車站](https://data.gov.tw/dataset/73233)
- [國土利用現況調查座標查詢](https://data.gov.tw/dataset/168062) · [國土測繪圖資服務說明](https://maps.nlsc.gov.tw/S09SOA/pro/intro.jsp)
- [政府資料開放授權條款](https://data.gov.tw/license)

### 技術文件

- [DuckDB：Parquet](https://duckdb.org/docs/data/parquet)
- [dbt：DuckDB setup](https://docs.getdbt.com/docs/local/connect-data-platform/duckdb-setup)
- [dbt-duckdb adapter](https://github.com/duckdb/dbt-duckdb)
- [dbt：Data tests](https://docs.getdbt.com/docs/build/data-tests)

## 8. Infra 建置藍圖

### 架構原則：一份可重建的歷史資料，不要養兩套真相

- **Raw：**保存官方原始 ZIP／CSV/XML，不覆寫；檔案依來源與發布批次歸檔。
- **Parquet：**Python 解析後寫成按批次保留的標準化資料。每列附 `source_release_id`、`ingested_at`、`parser_version` 等 lineage 欄位。它是可攜的 curated snapshot，供重跑與比對。
- **DuckDB：**本機分析資料庫，用來讀取 Parquet、提供 dbt 執行環境和儲存衍生 marts；可從 raw + Parquet 重建，所以不需要把 `.duckdb` 二進位檔當成 Git 裡的唯一資料來源。
- **dbt：**用 `dbt-duckdb` 將 Parquet 定義成 sources，依序建立 staging、intermediate、mart；轉換和測試集中在一套 dbt project。
- **Parquet 不等於每個 dbt model 都要額外輸出一份檔案。**先讓重要 marts 落在 DuckDB；需要交換、備份或外部消費的結果才匯出 Parquet，避免重複保存所有中間表。

`dbt-duckdb` 支援以 `external_location` 將 Parquet 檔案／多檔案定義成 dbt source；adapter 也有將 model 輸出至 Parquet 的 external materialization。MVP 可先讀取分批 Parquet 作為來源、將 staging 與 marts 存在 DuckDB；不要因為兩種功能都有，就一開始同時把每個 model 寫進資料庫和檔案。[dbt-duckdb README](https://github.com/duckdb/dbt-duckdb) · [DuckDB Parquet 文件](https://duckdb.org/docs/stable/data/parquet/overview)

### 建議目錄

```text
house_pricing/
├─ pyproject.toml                 # 專案與依賴宣告；提交 lockfile
├─ src/house_pricing/
│  ├─ cli.py                       # ingest / run-release 命令
│  └─ sources/moi_lvr.py           # 下載、manifest/schema 解析
├─ dbt/
│  ├─ dbt_project.yml
│  └─ models/
│     ├─ sources.yml               # 指向標準化 Parquet
│     ├─ staging/
│     ├─ intermediate/
│     └─ marts/
├─ tests/
│  ├─ unit/
│  └─ fixtures/                    # 小型合成資料，不放正式原始檔
├─ data/                            # 整個目錄不進 Git
│  ├─ raw/moi_lvr/sales/release_id=.../source.zip
│  ├─ parquet/moi_lvr/sales/release_id=.../{main,build,land,park}.parquet
│  ├─ warehouse/house_pricing.duckdb
│  └─ exports/
└─ research/
```

`release_id` 優先使用官方批次／發布資訊；若來源沒有穩定識別碼，就由發布時間加原始檔 checksum 組成，避免同一發布日的不同檔案被覆寫。Manifest 至少記錄來源 URL、發布與下載時間、checksum、schema hash、各表筆數、parser 版本和處理結果；不要把逐筆地址或原始交易資料放進 Git。

### Python ingestion 的責任

做一個可重複執行的 CLI，而非只存在 notebook 裡的一次性下載程式。概念上的入口例如：

```text
python -m house_pricing ingest --source moi_lvr_sales --release latest
python -m house_pricing run-release --source moi_lvr_sales --release <release_id>
```

每個 release 的 ingestion 流程：

1. 下載到暫存路徑，檢查 HTTP 結果、檔案大小與格式；完成後才原子移到正式 release 目錄。
2. 算 SHA-256。若來源檔 checksum 相同，標記為 no-op，不重複匯入。
3. 依 `MANIFEST` 與該批次 schema 解析主表、建物、土地、車位等檔案；將已知 schema 版本明確映射到 canonical 欄位。
4. 未知 schema、必要欄位消失或關聯資料不完整時 fail closed，保留 raw、輸出錯誤摘要並隔離該 release；不要猜欄位或靜默略過。
5. 通過預檢後寫出該批 Parquet 與 run manifest；不要覆寫舊 release。
6. 執行 dbt build；成功後才將 release 標成成功，保存 dbt run 結果與 DQ 摘要。

地址或交易的自然鍵尚未經驗證前，不要硬加「全表唯一」的 constraint。可以先用候選複合鍵產生重複率指標，再人工確認其穩定性。舊批次仍保留作為觀測紀錄；有官方異動資料時再納入狀態解析，不能僅因某次快照沒有一筆，就逕自判斷它已撤銷。

### dbt 專案怎麼切

```text
Parquet sources
   ├─ stg_lvr__main       型別、欄位名、空值、代碼正規化
   ├─ stg_lvr__building   建物欄位整理
   ├─ stg_lvr__parking    車位欄位整理
   ├─ int_lvr__transactions 依已驗證的關聯鍵整合交易明細
   └─ mart_comparable_sales   區域 × 屋型可比成交資料
```

- `sources.yml` 使用 adapter 支援的 `external_location` 指向 Parquet；路徑應配置化，不寫死某台電腦的資料目錄。
- Staging 優先用 view；mart 初期用 table，讓本機查詢容易重現。資料量和執行時間未成問題前，不做 incremental model。
- Python 負責外部下載、批次識別、schema 版本轉換和原始檔管理；dbt 負責 SQL model lineage 與轉換後測試，兩邊不要各自實作一套相同轉換。
- `dbt build` 是主要驗收入口；先對確定穩定的欄位加 `not_null`、`accepted_values`、`relationships` 和自訂 SQL tests。對還沒證明穩定的交易唯一鍵，先報告重複，不要設成會誤擋有效資料的唯一性假設。

### 開發與執行流程

1. 用 Python virtual environment 管理相依套件，在 `pyproject.toml` 和 lockfile 固定可重現的版本；安裝並驗證 `dbt-duckdb`，不要只記錄「安裝最新版」。
2. 建立 dbt project 和本機 profile。`profiles.yml` 放在使用者目錄的 `.dbt/`，DuckDB 路徑指向 Git 忽略的 `data/warehouse/house_pricing.duckdb`；不要提交本機路徑或憑證。
3. 先用合成 fixture 跑 Python parser，再確認 `dbt debug` 可連線、`dbt build` 能從來源 Parquet 建出 marts。
4. 提供一個單一 `run-release` 命令串接下載、解析、DQ preflight 和 `dbt build`；同一 release 重跑應得到 no-op 或相同結果，不產生重複資料。
5. 開發初期手動觸發；實際穩定跑過幾個官方批次後，再用 Windows Task Scheduler 依 1、11、21 日發布節奏執行。先不要為一個本機批次工作導入 Airflow 或 Dagster。

dbt profile 的基本結構可參考官方 setup，並以當時 adapter 支援的版本組合鎖定；DuckDB 檔案路徑及 dbt profile 應留在本機設定，不要照抄未驗證的範例路徑。[dbt DuckDB setup](https://docs.getdbt.com/docs/local/connect-data-platform/duckdb-setup) · [dbt-duckdb README](https://github.com/duckdb/dbt-duckdb)

### DQ 與測試分層

- **Python preflight：**ZIP 可讀、必需檔案存在、schema hash／欄名變動、批次筆數、檔案 checksum、解析錯誤比例。不可解析的 release 不升級為成功版本。
- **dbt tests：**欄位 not-null、代碼 accepted values、明細關聯完整性、價格／面積合理性，以及對已驗證鍵的重複檢查。
- **pytest／標準測試：**用合成 fixture 覆蓋已知 schema、欄位新增／改名、空檔、錯誤型別、重複交易、車位異常、修訂差異和 idempotent rerun。
- **端到端測試：**在暫存目錄用小型 fixture 執行 ingest → Parquet → DuckDB/dbt → mart；CI 不抓大批官方資料，也不依賴個人授權或私有檔案。
- **隔離規則：**已知可接受的可選欄位缺漏可 warning；必要欄位／schema 不符合則 quarantine；每個告警要有批次 ID 和原因，不能只留下 traceback。

### Git 與資料安全

把 `.venv/`、`data/`、`*.duckdb`、dbt `target/`、`dbt_packages/`、logs 與本機 `profiles.yml` 排除於 Git。只提交程式、schema mapping、SQL models、DQ 規則、無敏感資訊的 manifest 範例和合成 fixtures。正式資料是否能公開或轉散布，仍依資料提供機關的條款決定，不要把「可下載」當成「可把原始檔跟 repo 一起發布」。

### 建置完成的驗收條件

- 同一個發布批次可安全重跑，不會重複下載／重複計數；raw 原檔和歷史 release 未被覆寫。
- schema 變更可被偵測並留下可讀的 failure/quarantine 紀錄。
- 至少數個官方發布批次通過同一條管線，能追溯每個 mart 使用的 source release。
- dbt model lineage 與 tests 可在乾淨環境由 lockfile 重建；測試用 fixture，不依賴開發者本機資料。
- 能產出一份批次摘要：筆數、缺漏、重複候選、連接率、地址匹配率（若已啟用）及新增／變更／未再出現數。

這個階段 **不需要** Pi、Agent、MLflow、REST API、Postgres、Kafka、Docker 或雲端部署。Pi 可留作開發輔助；除非之後有明確、可評估的 Agent 任務，不要讓它成為資料更新成功的必要依賴。

## 9. 資料取得與建模前置查核

### 已從公開官方頁面確認

- data.gov.tw 買賣批次資料集提供 CSV、XML ZIP 下載；CSV ZIP 的公開連結目前列為 `https://plvr.land.moi.gov.tw/opendata/lvr_landAcsv.zip`。資料包列有 `MANIFEST.CSV` 與主檔、建物、土地、車位的 schema 字典；官方資料集描述發布節奏為每月 1、11、21 日。這確認「可從公開批次開始做 MVP」的入口，但不代表已成功下載、解析或驗證特定一期資料。
- data.gov.tw 的 Manifest 說明指出 Manifest 採 UTF-8 CSV，至少含 `name`，`schema`、`description` 可選；schema 檔以 `name`、`title` 描述資料欄位；Manifest 沒列出的檔案應忽略，schema 放 ZIP 根目錄。Parser 應以 Manifest 為檔案清單來源，不要硬編碼 ZIP 內所有檔名，也要處理大小寫差異與編碼。
- 官方查詢服務說明：資料庫已篩除顯著異於正常市場價格及特殊交易的資訊，因此不是全部成交案件；地圖點位是區位示意，非實際中心位置。官方所示交易單價會依車位價格／面積是否申報而變化：有提供時會扣除車位價與面積，未提供時可能以房地總價除建物移轉面積。不能把官方單價當成各列都可直接比較的無條件標準 target；應保留原欄位、建立可比較性旗標，分層檢查車位資料。
- 官方資料供應系統搜尋結果確認自 2025-08-01 起公告新增異動資料供應服務；本次能查到的公開內容沒有說明該服務的 schema、傳輸方式、案件識別碼或申請流程。不要在 pipeline 設計中假設它是公開 API，也不要在沒有實際申請／文件前依賴它。

### 對資料模型的影響

1. `MANIFEST` 和每期 schema 應視為資料合約輸入；保存原始 schema 檔與其 checksum，將欄位對應版本納入 release manifest。對未知欄位可以報告並人工審核，必要欄位消失則阻擋該批次發布。
2. `編號`／`移轉編號` 等可能的識別欄位在二手資料集出現，但僅靠欄名不能斷定其全期穩定、全域唯一或適合作為跨期主鍵。第一輪實際資料驗證前，將它們當作候選欄位；先量測同一期重複率、跨期欄位穩定性與連接率，不把唯一性寫成硬性假設。
3. 將官方下載批次定義為發布快照，而非完整交易母體；新增、欄位變更、未再出現均是觀察到的批次差異，不等同法律／業務上的新增、修正或撤銷事件。若要做事件狀態，必須取得官方異動規格或更強證據。
4. 原始單價與自算單價應分開保存。至少標記車位是否可拆分、缺失或資訊不足；比較案例與模型目標要明確選擇口徑並做敏感度分析，避免把不同計算方式混成一條單價序列。

### 單一 CSV ZIP 實測（2026-11-24）

依上面的官方 CSV ZIP URL 以 HTTP GET 下載一份到系統暫存檔，讀取完後刪除；沒有把資料放進 repo。這是一次性的來源抽查，不是 ingestion pipeline 或持久化資料集。

- HEAD 與 GET 均回 HTTP 200；回應 MIME 為 `application/zip`，宣告及實收大小均為 972,732 bytes。回應 `Last-Modified: Sat, 21 Nov 2026 00:06:12 GMT`。此次 ZIP SHA-256：`c44c970ddea7a5ce3dc441b77d6d6560636a993e39895498028ca7564cabc4cd`。這個 hash 只識別本次下載內容，不保證 URL 後續仍指向同一發布。
- ZIP 有 89 個 entries：Manifest 列出 83 個資料檔案，另有五個 schema 與 Manifest 本身。Manifest 是 UTF-8 可讀的 CSV，欄位為 `name`、`schema`、`description`，共 83 列；此次快照含 21 個主檔、21 個建物檔、21 個土地檔、19 個車位檔及 `build_time.xml`。這是檔案數，不代表全台行政區完整覆蓋；兩個沒有車位 CSV 的代碼也說明 parser 必須容忍 Manifest 未列出某區域／類型。
- Schema 欄位數：主檔 33、建物 9、土地 8、車位 5、時間 schema 1。實際表頭為中文欄名；主檔包含 `編號` 與 `移轉編號`，建物／土地／車位細項也含 `編號`。僅此一次快照仍不能證明 `編號` 跨發布穩定或唯一。
- 逐一讀取其中 82 個 CSV 後，確認每個 CSV 都有兩列欄名：第一列中文、第二列英文別名；82/82 第二列含 ASCII 英文欄名且欄數與第一列一致。若 parser 只跳過第一列，會把英文欄名當成一筆資料。本次排除兩列欄名後，主檔 7,413 列、建物 11,708 列、土地 11,138 列、車位 3,487 列；資料列欄數均與標頭相符。子表列數多於主表，提醒後續 join 不能假設一對一；仍需以實際 `編號` 關聯統計驗證基數與 orphan rows。
- Manifest 還列有 `build_time.xml`，對應 `schema-time.csv`。這次的快速檢查程式曾將 Manifest 所列檔案一律當 CSV 嘗試讀取，對 XML 產生欄數不符；這是檢查器未依副檔名分流，不是已證實的來源資料錯誤。正式 parser 應按格式處理 XML，並單獨驗證期程內容。
- 沒有輸出逐筆交易欄位值；只檢視欄名、列數和欄寬。HTTP 回應及檔案雜湊記錄於上方；下載檔只在暫存／記憶體中抽查後刪除，沒有保存到 repo 或 Git。

### 其他尚待驗證的來源問題

- 已手動讀到本 release 的 `build_time.xml` 宣告買賣案件登記日期為 2026-11-01 至 2026-11-10；但 downloader 目前只驗證 XML well-formed，尚未把期程寫入 release metadata 或跨批次核對。需要再確認歷史批次取得方式與每期內容涵蓋範圍。
- 用至少兩個不同發布批次對照 schema hash、欄位增減、候選識別欄位及同筆交易變化；在此之前不承諾主鍵或修訂追蹤方案。
- 單獨查明異動資料服務是否需要申請／付費、交付格式、頻率、狀態碼與識別鍵；未取得官方明確答覆前維持「批次快照差異」方案。
- 在任何公開原始資料、快取或衍生欄位前，核對實際下載頁授權與再散布條件；data.gov.tw 上的授權標示可作線索，但不代替對供應系統條款的確認。

**本節狀態：**已完成單一官方 CSV ZIP 的連線、封裝、Manifest、schema、CSV 表頭及列寬抽查，並手動讀取該 release 的期程文字；尚未自動解析期程、驗證跨批次 schema／主鍵／修訂行為、歷史資料取得方式或授權再散布細節。

**本機工具環境（2026-11-24）：**在目前 Linux workspace 使用 Python 3.12.3、uv 0.13.9 建立 `.venv`，並以 `pyproject.toml`／`uv.lock` 鎖定 `duckdb 2.0.1`、`polars 2.1.0`、`dbt-duckdb 1.11.1`（含 `dbt-core 1.12.7`）；`.venv/` 已加入 `.gitignore`。DuckDB／Polars import 與簡單查詢通過；正式 dbt project、release-scoped Parquet 與 DuckDB/dbt pipeline 已在第 11 節建立並以 `dbt debug`／`dbt build` 驗證。dbt profile 由 runner 暫時產生，未提交；未使用 Docker，且尚未在 Windows 環境驗證。

## 10. 官方買賣資料下載 MVP（2026-11-24）

### 做了什麼

- `scripts/download_lvr_sales.py`：從官方 CSV ZIP URL 下載到同目錄暫存檔，先驗證成功後再原子移至正式檔名；以 SHA-256 作 content-addressed release ID，重複取得同一內容不覆寫歷史檔，回報 `unchanged`。
- 下載後 fail-closed 檢查 HTTP status、Content-Type、Content-Length、ZIP CRC、Manifest UTF-8／引用檔案、schema `name/title`、資料 CSV 中文與英文兩列表頭、schema 欄數、每筆列寬，以及 XML 是否 well-formed。CSV 列數排除兩列表頭後寫入 JSON sidecar；原 ZIP 不解壓、不修改。
- 正式下載位置為 `data/raw/moi_lvr/sales/`，整個 `data/` 已在 `.gitignore`，原始政府資料和 sidecar 不會被 Git 追蹤。
- `tests/test_download_lvr_sales.py` 使用合成 ZIP 驗證正常讀取、Manifest 缺檔拒絕、CSV 欄數錯誤拒絕、相同 checksum 重跑不重複落檔。

### 實際驗收與重跑方式

```bash
uv run python -m unittest discover -s tests -v
uv run python scripts/download_lvr_sales.py
sha256sum data/raw/moi_lvr/sales/*.zip
```

本次單次下載回 HTTP 200，972,732 bytes；SHA-256 為 `c44c970ddea7a5ce3dc441b77d6d6560636a993e39895498028ca7564cabc4cd`，共驗過 83 筆 Manifest entries（82 CSV、1 XML）。排除兩列欄名後：main 7,413、build 11,708、land 11,138、park 3,487 列。首次 CLI 執行為 `downloaded`，再次執行為 `unchanged`，checksum 與列數相同；4 個單元測試全部通過，磁碟檔案 hash 與 sidecar 一致。

**當時的驗收判斷：**本節記錄了下載階段的驗收證據；後續 Parquet、DuckDB 與 dbt 的端到端 MVP 已另記於第 11 節。仍未做跨 release 比對、排程或 Windows 測試，也不代表確認原始資料可再散布。下載 MVP 使用標準函式庫，不需 Docker。

參考： [官方買賣批次資料集](https://data.gov.tw/dataset/25119) · [CSV ZIP](https://plvr.land.moi.gov.tw/opendata/lvr_landAcsv.zip) · [Manifest 格式 FAQ](https://data.gov.tw/faqs/633) · [實價查詢服務說明](https://lvr.land.moi.gov.tw/jsp/qa.jsp) · [資料供應系統公告](https://plvr.land.moi.gov.tw/Download/)

## 11. Parquet → DuckDB → dbt 端到端 MVP（2026-11-24）

### 實作內容

- `scripts/prepare_lvr_parquet.py` 讀取已校驗的 ZIP Manifest，使用 Polars 將四類 CSV 轉為 release-scoped `main.parquet`、`build.parquet`、`land.parquet`、`park.parquet`。保留原欄位為字串，避免 ingestion 階段推測或損失格式；加上 `source_release_id`、`source_file`、`source_row_number`、`source_row_id`、來源描述、parser 版本及匯入時間。英文別名表頭不當作資料列。轉換先寫暫存目錄，成功後原子升級；同 release 重跑會驗 checksum 並回報 `unchanged`。
- `dbt/` 設定 `dbt-duckdb` Parquet external sources；四個 staging views 分別整理買賣主檔、建物、土地、車位，價格／面積轉型使用 `try_cast` 並保留原始字串欄位；mart 是行政區 × 交易標的 × 建物型態的交易筆數與可解析總價筆數彙總。staging 不帶出逐筆門牌欄位。交易主檔與細項目前分開保留，尚未假設 `編號` 是已驗證的一對多關聯鍵。
- `scripts/run_lvr_pipeline.py` 串接最新批次下載 → Parquet → 暫時 profile → `dbt debug` → `dbt build`。profile 指向被忽略的 `data/warehouse/house_pricing.duckdb`，沒有把機器路徑或 profile 寫入 Git。
- `tests/test_parquet_dbt_pipeline.py` 用小型合成 ZIP 做 Parquet 轉換／重跑測試，並真的呼叫 dbt debug/build、檢查 mart 結果；與下載階段測試合計 7 個 unittest。

### 官方批次實跑結果與確認方式

```bash
uv run python -m unittest discover -s tests -v
uv run python -m scripts.run_lvr_pipeline
```

這次端到端官方資料執行結果：下載 `unchanged`（與已保存 SHA 相同）；Parquet `unchanged`；DuckDB profile 連線 PASS；dbt 找到 4 sources、4 staging views、1 mart 與 13 個 data tests；`dbt build` 18/18 PASS。DuckDB 中 staging row counts 與 Parquet 對上：main 7,413、build 11,708、land 11,138、park 3,487；mart 產生 1,135 個彙總群組。現有 release 檔案及資料庫都放在 Git 忽略的 `data/`。

**如何判斷這段管線通過：**測試命令 exit code 為 0；runner 各階段未中斷；重跑顯示相同 release checksum 與兩個 `unchanged`；dbt debug 成功連線；dbt build 的模型和 tests 全通過；再用 DuckDB 查到 staging 數量與 Parquet manifest 相等，且 mart 非空。合成 fixture 已測試 Manifest 引用檔缺失、CSV 欄數錯誤、同一 release 重跑 no-op；dbt 還會檢查產生的 `source_row_id` 唯一且非空。

**範圍限制：**這是單一 release 的 end-to-end POC/MVP，不等於價格估值模型或 production scheduler。尚未跨期修訂比對、還未正式連結明細表、沒有地址 geocoding、沒有回測或 UI；數值 cast 失敗保留為 NULL 並以 mart 計數，尚未做欄位精度／單位業務驗證。此 Linux runtime 的結果不保證 Windows 環境已驗證。

## 12. 當前 release 資料盤點與清理方向（2026-11-24）

### 目前資料長什麼樣

- 這個 release 不是歷史全量資料。`build_time.xml` 的買賣登記日期窗是 **2026-11-01 至 2026-11-10**；目前一批 7,413 筆主檔只覆蓋這段期間。建模需要多期／歷史樣本，先查可取得的歷史批次，或從現在開始每次發布即保存不可變 release；不可以只用這一批聲稱能泛化到全台。
- 主檔 33 個來源欄位（7,413 列）、建物 9 欄（11,708 列）、土地 8 欄（11,138 列）、車位 5 欄（3,487 列）。此外 Parquet 加 lineage 欄位。四表來源值目前以字串保留；欄名含交易種類、面積、總價／單價、型態、樓層、格局、屋齡、地址文字、地號等。
- 主檔 21 個來源區域描述、301 個 `鄉鎮市區` 值；這是目前 Manifest 中觀察到的區域數，不保證全台行政區完整覆蓋。當地圖要表示「全台」時，應先將行政區列表對齊正式行政區清冊，並區分「該期沒有成交」和「來源檔缺失」。
- 當前來源表沒有 latitude/longitude 欄。主檔的 `土地位置建物門牌` 7,413/7,413 非空、6,999 個不同文字值；7,412 筆含數字，另有 7,412 筆含「號」字樣（只比對格式，未輸出原始值）。這只能說地址字串看似有門牌標記，**不證明地址正確、座標可精確 geocode 或代表實際中心點**。本次沒有輸出任何原始地址值。

### 可量測的品質現象（僅限這一批）

- 主檔缺漏較多的欄位包括：非都市土地使用分區／編定約 80%、移轉編號約 71%、車位類別約 59%、建築完成年月與主要建材各約 26%、總樓層／移轉層次等約 26%。部分是交易種類或申報情境下的結構性不適用，不能一律填值或刪列。建物子表的屋齡約 41% 空白、建物分層約 50% 空白；車位面積約 12% 空白。
- 主檔交易種類分布：房地＋車位 2,956、房地 2,497、土地 1,855、車位 73、建物 32。建物移轉總面積為 0 的 1,854 筆中，1,853 筆是土地交易；零面積不等於全表資料壞掉，但這些列不應混入住宅建物的 per-sqm 樣本。建物型態「其他」也高度包含非房地交易，應先按交易標的分 cohort 再使用。
- 單價欄有 75 筆空白、139 筆為 0（其中 138 筆是土地類）；車位類 73 筆的單價都空白。總價在本批都可解析成整數文字，但整體價格橫跨土地、車位、建物、房地，不能直接套一套 outlier 門檻或同一個估價 target。
- 主要欄位 `交易年月日` 有 7,411 筆 7 位數表示及 2 筆 6 位數表示；建築完成年月存在不同長度與缺漏。應按欄位定義設計民國年月／年月日 parser，遇到觀察到的非典型長度時先標成待判定，建立 `parse_status`，而不是靠全欄強制 cast。建物／土地面積的文字表示有小數且部分精度超過兩位；保留 raw，先釐清面積精度和單位，再決定儲存的 decimal scale。
- 本批主檔 `編號` 7,413 筆皆非空且唯一。建物 11,708 列對應 5,559 個主檔編號、土地 11,138 列對應 7,352 個、車位 3,487 列對應 3,035 個；本批所有子表編號都能在主檔找到，但子表是明顯的一對多。關聯成立只在本期觀察到，尚不證明跨期穩定。日後 join 前應先依 `編號` 聚合子表，避免重複放大主檔價格；不要把目前產生的 `source_row_id` 當成跨 release 交易主鍵。

### 建議清理與建模順序

1. **Bronze 不改值：**保留來源 ZIP、checksum、Manifest、原始 schema 與 release 期程。Parquet string raw 欄位繼續保留，清理結果另加 typed 欄位與 parse/error flags。
2. **先切交易 cohort：**房地、房地＋車位、土地、車位、單獨建物分開報告。若 MVP 是一般住宅估價，先只比較房地兩類，測試車位扣除與未扣除口徑；土地／車位／單獨建物不併入同一個房價模型。不要只因零面積或缺單價就刪除全表列。
3. **日期／數值解析可追溯：**清掉空白後轉 typed columns，保留 raw；日期採欄位專屬 ROC parser，面積按原始精度存 DECIMAL，總價／單價按整數元或文件定義轉型。為無法解析、零／負值、缺漏、極端值增加旗標，先按交易 cohort 與可比面積分析，再決定排除或人工審核。
4. **交易特徵建模前再連明細：**在一筆主檔交易層級聚合建物數／面積、土地數／面積、車位數／面積與價格；保留各表 rows 和匹配率。先決定多建物、多車位及面積口徑，不做直接扁平 join。
5. **逐步增加地理精度：**目前可安全做的第一層是行政區 join 至官方界線 polygon，並標示行政區層級的不確定性。若要地點特徵細到門牌／地號，另建 geocoding／地址匹配表，保存座標來源、匹配等級、分數、行政區／門牌精度及版本；抽樣人工驗證後才用於 model。公開地圖先用行政區或有足夠樣本的彙總格網，不直接揭露逐筆點位。
6. **先明確 target，再擴張全台：**MVP 優先輸出地點＋物件條件下的「每坪價格區間」，之後可依輸入面積換算物件總價區間。官方欄位是元／平方公尺，canonical/raw 層保留該單位；展示時用 1 坪 = 3.305785 平方公尺轉成元／坪，避免重複轉換與捨入。先選一種住宅交易 cohort 和車位口徑，做近期可比案例／簡單 baseline，再以時間切分回測、另外做地理 holdout 檢查空間泛化。地圖要固定或讓使用者選擇物件情境（型態、面積、屋齡等），每區顯示樣本量、資料日期、位置精度及區間寬度；不以隨機 train/test 或未校準分數宣稱可靠機率。

### 歷史批次下載與循序回補（2026-11-24）

- 官方資料集 [18703「非本期發布之實價批次資料」](https://data.gov.tw/dataset/18703) 公開列出 15 個季度 CSV ZIP：112S1–115S3（2023 Q1–2026 Q3）；資料集備註雖稱資料自民國 101 年起提供，公開清單不代表 2012 年起每季都可下載。入口：[內政部 DownloadOpenData](https://plvr.land.moi.gov.tw/DownloadOpenData)。
- 已實際下載並轉換清單中的 **15/15 季**，使用 `uv run python -m scripts.backfill_lvr_sales --start 112S1 --end 115S3`。原 ZIP 與 Parquet 分別放在 `data/raw/moi_lvr/sales_history/season=<season>/`、`data/parquet/moi_lvr/sales_history/season=<season>/`，均由 `.gitignore` 排除。原始 ZIP 總計 **232,751,016 bytes**；挑選的買賣主檔共 **1,307,345 rows**，連同建物、土地、車位明細共 **6,099,866 rows**。每個季度依 ZIP SHA-256 保存，不覆寫舊 checksum。
- 15 份 `build_time.xml` 顯示登記日期窗由 111-12-11 至 115-09-10，季度窗口前後銜接；因此 112S1 資料其實包含部分 2022-12 的登記案件，不能把季資料期別直接等同曆年季度成交日。這只確認來源宣告的登記日期範圍，不證明沒有跨期重複交易或後續修訂。
- 歷史 ZIP 同時含 schema-main（33 欄，`*_lvr_land_a*` 一般買賣）、schema-main-sale（31 欄，`*_lvr_land_b*` 預售屋買賣）、schema-main-rent（35 欄，`*_lvr_land_c*` 租賃）。本次的產品 cohort 僅選 `*_lvr_land_a.csv` 及其 build/land/park 明細，排除預售屋及租賃，沒有把不同 schema 的主檔混堆。下載器允許歷史 endpoint 回傳的 `application/octet-stream`，但仍完整檢查 ZIP CRC、Manifest、schema、選定 CSV 欄寬；未選 cohort 的 CSV 不因其列寬問題阻擋一般買賣回補，但 Manifest 沒有一般買賣主檔的歷史包會在寫入 ZIP 或 sidecar 之前被拒絕。115S2 ZIP 本身為 14,705,972 bytes、SHA-256 `6b4c148bad106a235dddf214001d605ff9ffa45ac50561f7125c6d7fa795d4da`。
- `scripts.backfill_lvr_sales` 依序迴圈下載並轉換每季；重新跑 115S3 後回報 download `unchanged`、Parquet `unchanged`，證明對該批次可重跑且不重複產生 Parquet。為檢查官方是否修訂舊季度，重跑仍會 GET 該季度 URL 再比 checksum；不是跳過網路的 cache。若歷史 ZIP 變動，新 checksum 會形成另一份不可變 release，尚未自動判定或合併修訂。
- **循序回補可行；完整 incremental analytics 尚未完成。**目前資料是各季度獨立的 snapshot Parquet，還沒有跨季 union/dbt mart、跨期交易去重、異動語意處理或定期排程。下一步應把各季 append/union 成有 `source_quarter` 與 `source_release_id` lineage 的分析來源，量測跨季重複／修訂後，再決定 incremental merge key；不能只因季度窗口銜接就把「逐季下載」視為官方事件流。

**本節證據界線：**這次驗證只涵蓋官方目錄列出的 15 季、所選一般買賣 cohort 及本機 Linux pipeline；沒有證據顯示資料集列出的季別等於民國 101 年以來完整連續資料。原始逐筆地址未輸出或加入 Git。本節的批次下載和轉換也不代表已實作估價、地理編碼或完成模型。
