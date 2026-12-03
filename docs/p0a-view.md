# P0a：本機成交地圖、固定問答與 HTML 匯出

從 repo 根目錄執行：

```sh
uv run --locked python -m app.p0a
```

程式只綁 `127.0.0.1:8000`，關閉終端程式即可停止。另一台裝置用自己的 SSH 目標轉發，再在該裝置的瀏覽器開 `127.0.0.1:8000`：

```sh
ssh -N -L 127.0.0.1:8000:127.0.0.1:8000 user@host
```

- 「下載 HTML 報表」會下載 `p0a-2022-2026.html`。可離線開啟，不含座標、逐筆資料、模型問答或遠端資源。
- 地圖依賴瀏覽器的 WebGL2，MapLibre GL JS 5.24.1 隨服務本機提供（授權見 `app/static/maplibre/LICENSE.txt`）。瀏覽器依地圖視窗向 OpenStreetMap 請求底圖圖磚。
- 地圖滿版顯示。左上角可開關成交點及群聚密度。圈內數字是成交筆數，點擊群組會放大。關閉群聚後，成交點逐筆顯示。
- 成交摘要與問答浮在地圖上。小螢幕可從底部開啟摘要。季度表與 Q4 問答按各年同季合併。
- Chat 透過主機上的 Pi 1.6.0 執行，Pi 必須在 `PATH` 上，並以執行本服務的同一個 Linux 帳號登入過 `openai-codex`。本服務不需要也不讀取 API key，不要把任何金鑰放進命令列、文件、環境變數說明或瀏覽器。
- 模型固定為 `gpt-6-luna`，不可由介面或請求切換。每次點擊問題會啟動一個獨立的 Pi 程序，單次作答期限為 45 秒，逾時即回報失敗。Pi 內部可能自行重試，因此單次點擊的模型請求數可能超過一次。
- 外送內容僅限固定的應用程式指令、固定的兩個問題與分類 schema。快照資料與答案組裝留在主機。
- 若 Pi 未安裝、未登入或無法執行，地圖與 HTML 報表仍可使用，只有問答功能不可用。
- 問答只接受覆蓋率、Q4 單價中位數兩題。
- 服務啟動時一次讀取 [P0a 資料層](p0a-data.md) 定義的 2022–2026 年中山區房地成交和當時的門牌定位快取。地圖、摘要、問答及匯出共用這份啟動快照。重新啟動服務會讀取目前的定位結果。

```sh
uv run --locked --with pytest python -m pytest -q tests/test_p0a_data.py tests/test_p0a_service.py tests/test_p0a_report.py
```

## P0b 村里探索（獨立服務）

P0b 從已驗證的快照目錄啟動。下方命令使用 2026-12-03 的全臺快照。回退時可用本頁前段的 P0a 命令。

```sh
uv run --locked python -m app.p0b --snapshot data/p0b/snapshot-2026-12-03-v3
```

- 同樣只綁 `127.0.0.1`。啟動時驗證 manifest 與兩個檔案的 SHA-256，驗證失敗即退出。
- 地圖全臺滿版，放大到 zoom 11 時載入村里界。點地圖或用選單選里後，可查看逐年表、固定問答及 HTML 報表。
- 問答只外送固定的兩句通用問句與分類 schema；村里、快照與座標不送出 Pi。
- 報表只含所選村里的彙總，不含座標或腳本，與 P0a 報表相同的快取與來源標頭。
- 測試：`uv run --locked --with pytest python -m pytest -q tests/test_p0b_service.py`（builder 測試 `tests/test_p0b_data.py` 需要 GIS 套件，缺少時略過）。
