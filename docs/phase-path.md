# Phase Path：成交地圖 → 空間聯動 → 視覺化擴充

[North Star](north-star.md) 定義長期契約；本頁記錄 M01 → M02 的實作順序與驗收。這是計畫，不代表功能已完成。LangGraph 先納入一條可驗收的查詢路徑，不等於提前展開完整 M05。

## P0a-data：資料層 walking skeleton（② → ③ → ⑥ 的前置）

先釘選一個 `112S1` release 與同一 SQLite 讀取交易的 geocode 快照，以來源鍵保留未定位成交，輸出中山區 2022 年已定位成交的季度申報單價中位數、`n`、有效單價成交的行政區定位覆蓋率與快照識別（分母先排除無效單價，另報過濾前筆數）。完整範圍、重跑方式及限制見 [P0a 資料層](p0a-data.md)。合成測試與獨立聚合需核對 join 不增列、過濾、單位、中位數、覆蓋率和空結果；快照不得覆寫。此階段完成不等於下方完整 P0a 完成。

## P0a：Walking skeleton（② → ③ → ⑥ → ⑦ → ⑧）

- **固定範圍：** 讀取已匯入的 2022–2026 年台北市中山區房地成交。服務從同一個 SQLite 唯讀交易取得啟動快照。保留未定位列作覆蓋率分母。只有 `address / matched` 且單價有效的成交進地圖和季度價格表。見 [P0a 資料層](p0a-data.md)。
- **一頁一個本機服務：** FastAPI、Jinja2 與 MapLibre。滿版地圖可開關成交點與成交群聚。浮動面板顯示定位覆蓋率、各年同季合併的中位數與 `n)，以及「問這張圖」。私人 HTML 匯出只含彙總。啟動、SSH 轉發及憑證設定見 [P0a 服務](p0a-view.md)。
- **兩個固定問題：** 同一進程執行 LangGraph，由 Pi CLI 透過 `openai-codex` 登入呼叫 `gpt-6-luna` 判讀覆蓋率或 Q4 中位數，再讀同一快照。只外送固定問題、指令和分類 schema。不開放自由輸入，不支援其他地區、估價或任意 SQL。

**2026-12-03 驗收：** 私人服務以 6,924 筆有效單價成交為分母，顯示 572 筆門牌定位成交。Chromium 驗證桌面及手機滿版、數字群聚、點群放大、圖層切換與 HTML 下載。Q4 實際問答與摘要表一致，並回傳匯出報表的快照識別。

**原始單一批次驗收：** 同一 pin 重跑一致，join 不增列；DuckDB 與獨立 Polars 的四季結果一致。瀏覽器已核對 347 個地圖 feature、覆蓋率 347/350 和 Q4 的 n=332／199,378.5 元/m²。所有點落在中山區附近的粗略外框，未逐筆核對門牌精度。下載 HTML 以瀏覽器離線模式開啟，未發網路請求。r4 只開放兩題；其他問題 ID 會被拒絕，不開放自由輸入。兩題已在臨時 loopback 服務經瀏覽器、LangGraph 與 Pi GPT-6 Luna 通過，回傳同一快照 ID。尚未確認使用者裝置的 SSH 轉發。

## P0b：村里年度成交探索（④、⑥–⑧）

第一個空間單位採 NLSC `2026-08-17` 版村里界。村里摘要使用唯一落入一個具名村里的已定位成交（`status = assigned`）。村里圖形排除宜蘭縣龜山島（頭城鎮龜山里保留本島部分）。[村里界研究](../research/nlsc-village-boundaries.md)

- **建置：** `scripts/p0b_data.py build` 讀取已釘選的 LVR release 與 MOA 定位狀態，輸出新目錄 `transactions.parquet`、`villages.parquet`、`manifest.json`（含兩檔與界線、release 的 SHA-256）。既有目錄不覆寫；界線 hash 不符即失敗。
- **服務：** `python -m app.p0b --snapshot DIR [--port 8000]` 綁 `127.0.0.1`，啟動時驗證 manifest 與兩個檔案的 hash 與 schema，只讀需要的 Parquet 欄位。`/api/overview` 提供全台已定位點；`/api/villages` 依視窗載入村里多邊形（zoom ≥ 11）；`/api/scope` 與問答、報表共用同一份村里年度表（2022–2026；n=0 無已定位成交，n 1–4 樣本不足，n ≥ 5 才給中位數）。
- **前端：** 全臺滿版地圖與群聚。選里後顯示逐年摘要（中位數以萬元/坪顯示，1 坪 = 400/121 m²）、兩題固定問答及 HTML 報表；地圖只高亮所選村里，全臺成交點與群聚保持顯示。同名村里以代碼區分。清除選取會回到全臺地圖。
- **2026-12-03 驗收：** 16 個批次重算得 441,615 筆成交、7,610 個可選村里，其中 22,772 筆成交唯一落里。Chromium 驗證桌面、手機、選里、清除、舊問答回應防護與 HTML 下載。合成測試核對 0／9／10 筆門檻、10 筆的中位數 550、同名村里、過期快照及匯出一致性。

## P1：先補分布，再擴 Visualization V0.1（⑥–⑧）

先把季度表延伸成 **P50 線 + P25–P75 帶**，再以資料量足夠的屋型或地區加入 **Box Plot**。區間描述成交價格分布，不是信賴區間，也不是同一物件的漲幅。分組或跨期比較要顯示各組 `n`、單位與篩選，避免把成交組成差異解讀成價格變動。

| 分析意圖 | 第一批 Chart Registry 白名單 |
|---|---|
| 查數值 | Table |
| 時間分布 | Quantile Band |
| 分組分布比較 | Box Plot |

Registry 由程式依意圖及已驗證的結果型別選元件，組成受 schema 約束的 `DashboardSpec`；只釋出各階段已支援的配對。用固定 Vega-Lite 規格呈現統計圖，用 MapLibre 呈現空間圖層。Agent 不輸出可執行的 SQL、HTML、JavaScript 或任意 Vega-Lite spec。

**驗收：** 測試同一資料範圍下能選到正確的圖，缺少必要欄位或樣本不足時不畫；圖、表與 chat 共用同一份工具證據。

**後續路線，不是 skeleton 門檻：** 其餘統計圖（Histogram、Bar、Scatter、Time Series、Heatmap、ECDF、KPI delta/sparkline）、Point Cluster、Choropleth、時間滑桿、更多 cross-filter、更多圖層與 CSV／HTML 匯出，依使用情境擴充。空間密度與價格圖層分開；Moran、variogram、殘差和模型診斷留給 Research Workspace。等資料量或效能實測有需要，再評估 deck.gl 或向量圖磚。
