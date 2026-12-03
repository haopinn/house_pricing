# P0a：本機成交地圖與固定問答

從 repo 根目錄執行：

```sh
uv run --locked python -m app.p0a
```

程式只綁 `127.0.0.1:8000`，關閉終端程式即可停止。另一台裝置用自己的 SSH 目標轉發，再在該裝置的瀏覽器開 `127.0.0.1:8000`：

```sh
ssh -N -L 127.0.0.1:8000:127.0.0.1:8000 user@host
```

- 2026-12-03 移除 HTML 報表。舊的 `/report.html` 回傳 404。
- 地圖依賴瀏覽器的 WebGL2，MapLibre GL JS 5.24.1 隨服務本機提供（授權見 `app/static/maplibre/LICENSE.txt`）。瀏覽器依地圖視窗向 OpenStreetMap 請求底圖圖磚。
- 地圖滿版顯示。左上角可開關成交點及群聚密度。圈內數字是成交筆數，點擊群組會放大。關閉群聚後，成交點逐筆顯示。
- 成交摘要與問答浮在地圖上。小螢幕可從底部開啟摘要。季度表與 Q4 問答按各年同季合併。
- Chat 透過主機上的 Pi 1.6.0 執行，Pi 必須在 `PATH` 上，並以執行本服務的同一個 Linux 帳號登入過 `openai-codex`。本服務不需要也不讀取 API key，不要把任何金鑰放進命令列、文件、環境變數說明或瀏覽器。
- 模型固定為 `gpt-6-luna`，不可由介面或請求切換。每次點擊問題會啟動一個獨立的 Pi 程序，單次作答期限為 45 秒，逾時即回報失敗。Pi 內部可能自行重試，因此單次點擊的模型請求數可能超過一次。
- 外送內容僅限固定的應用程式指令、固定的兩個問題與分類 schema。資料、版本識別與答案組裝留在主機。
- 若 Pi 未安裝、未登入或無法執行，地圖與摘要仍可使用，只有問答功能不可用。
- 問答只接受覆蓋率、Q4 單價中位數兩題。
- 每次開頁或點擊問題，從 MOA SQLite 唯讀讀取一次已提交的定位結果。`revision` 改變時，問答回應附上同一版本的地圖點與摘要。見 [P0a 資料層](p0a-data.md)。
- SQLite 暫時無法讀取時回傳 503。頁面保留先前顯示的資料並提示重試。

P0a 測試指令如下。

```sh
uv run --locked --with pytest python -m pytest -q tests/test_p0a_data.py tests/test_p0a_service.py
```

## P0b 村里探索（獨立服務）

P0b 直接讀取 MOA SQLite 與 LVR Parquet。啟動指令會載入 GIS 套件。

```sh
uv run --locked --extra p0b python -m app.p0b
```

- 同樣只綁 `127.0.0.1`，預設 port 8000，可用 `--port` 指定。啟動時驗證 NLSC 村里界的 SHA-256 並準備幾何，只做一次；無法讀取時直接退出。
- 地圖全臺滿版，放大到 zoom 11 時載入村里界。點地圖或用選單選里後，可查看逐年表與固定問答。選里時地圖仍顯示全臺成交點，只高亮所選村里。
- 每次開頁、選里或問答都讀取一次已提交的定位結果；`/api/overview`、`/api/scope` 與 `/api/chat` 回傳 `revision`。`revision` 改變時，回應附上新的全臺 `overview`，地圖只替換成交點，保留視窗與圖層設定。
- 問答只外送固定的兩句通用問句與分類 schema；村里、版本與座標不送出 Pi。
- 效能：`/api/overview` 與 `/api/villages` 以 `JSONResponse` 直接輸出；大於 1 KB 的回應由 GZip（level 3）壓縮，線路格式不變。
- 部署 MOA 爬蟲時以 `uv sync --inexact --locked --extra p0b` 準備同一個 `.venv` 和 GIS 套件。停下 MOA 寫入器並備份 SQLite 後，執行 `.venv/bin/python -m scripts.geocode_moa_locations --backfill-villages`，再啟動 MOA 與 P0b。P0b 會用同一版界線判斷缺漏的落里。
- 回退時用上一版程式啟動 MOA 與 P0b。保留正式 SQLite 裡已提交的定位與新增的村里表。
- 用 `uv run --locked --extra p0b --with pytest python -m pytest -q tests/test_p0b_data.py tests/test_p0b_service.py` 跑 P0b 測試。
