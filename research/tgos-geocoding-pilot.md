# TGOS 門牌 geocoding 試點

使用內政部 [TGOS v4.0 門牌地址定位 API](https://addr.tgos.tw/AddrWS/v40/QueryAddr.asmx?op=QueryAddr)，不是爬圖台或地號查詢。`TGOS_APP_ID` 和 `TGOS_API_KEY` 必須是該服務核發給你的憑證。先確認授權適用於本用途、地址傳輸、使用配額與結果保存；3 秒間隔不能替代授權。若要跑大批次，優先確認 [TGOS 批次地址比對服務](https://www.gov.tw/News_Content_2_371654)，不要靠多開程序或分割快取提高請求量。

## 使用方式

1. 在 Git 忽略的 `data/geocoding/` 下準備 UTF-8 CSV，欄名為 `address`，每列為人工或其他流程確認過的完整門牌（縣市、鄉鎮市區、門牌號）。不要放地號、門牌區間或不確定的字串。腳本僅做 Unicode 與空白正規化，不猜樓層、行政區或門牌；CSV 的其他欄不會被送出。
2. 先預覽筆數。這不連 TGOS、不建資料庫，也不列印原始地址。

   ```bash
   uv run --locked python -m scripts.geocode_tgos --input data/geocoding/pilot.csv
   ```

3. 確認授權與輸入後，在本機以環境變數提供憑證（不要寫進 Git、CSV 或命令列），再送出少量查詢：

   ```bash
   uv run --locked python -m scripts.geocode_tgos \
     --input data/geocoding/pilot.csv --execute --limit 10 --interval 3
   ```

腳本單線程，每次回應後至少等 3 秒才發下一筆，預設每次執行最多 50 個新請求。HTTP 429／503 會停止，依 `Retry-After` 冷卻（缺值時 5 分鐘），冷卻記錄跨重跑保留在同一快取。不自動重試，其他 HTTP／格式錯誤也會停止。重跑跳過已記錄的地址；若日後要重新查已記錄的 `no_match` 或 `review`，應先檢查原因與服務配額，再決定是否重新處理，不能把快取當作無限制重試佇列。

## 產物與限制

- 預設資料庫 `data/geocoding/tgos.sqlite3` 的 `geocodes` 表以 `address_key()` 雜湊對照正規化地址，保存匹配結果、坐標系與檢查時間；不保存原始地址、回應本文或憑證。門牌雜湊和精確座標仍不是匿名資料，不發布 SQLite 或逐筆點位。
- 要求單一「完全比對」且回應申明 EPSG:3826 才保存 `x`、`y`。`no_match`／`review` 無座標，不用鄰近門牌或行政區中心填補。完全比對是供應商的標示，**尚不是精度驗證**；下一步用同 CRS 的 NLSC 邊界做點落區與抽樣驗點，再決定能否用於估價。
- 此版本按官方文件實作，以合成 HTTP 回應測試；未使用正式憑證，未向 TGOS 傳送實價登錄資料，亦未驗證實際回傳或命中率。
