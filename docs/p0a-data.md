# P0a 資料層：固定切片與季度統計

`python -m scripts.p0a_data` 使用現有 dbt staging SQL、DuckDB 與 MOA SQLite 的唯讀交易。`pin` 從同一讀取交易匯出兩張表到新目錄，保存 SHA-256；不碰共用匯出檔或呼叫外部服務。目錄已存在時拒絕覆寫。摘要執行時重新驗證兩個 hash；成交 Parquet hash 也在輸出中，重跑時須核對它與原值相同。

## 地圖服務的啟動快照

- `app.p0a` 讀取 [MOA 定位批次清單](../scripts/moa_location_releases.txt) 中已匯入的成交，依下方的交易類型與單價口徑選出 2022–2026 年臺北市中山區資料。
- 每次啟動從同一個 SQLite 唯讀交易讀取這批成交的定位狀態。以來源列為單位，保留尚未定位的列作覆蓋率分母。地圖與季度單價使用有效單價且匹配門牌的成交，季度按各年同季合併。
- API 和離線報表保留快照識別。逐筆座標只供私人地圖使用。

## 重跑原始單一批次切片

```sh
release=sha256-bfce4e0256476e41bdc7245a8b574a0a9aca4f95c6d6d6e0f667a52a678c555e
main="data/parquet/moi_lvr/sales_history/season=112S1/$release/main.parquet"
snapshot=data/geocoding/moa-locations/p0a-112s1-release-snapshot
.venv/bin/python -m scripts.p0a_data summary "$main" "$snapshot" "$release"
```

本機快照不進 Git；`pin` 只匯出指定 release 的來源關聯與其引用的定位資料。建立**新**快照時，以 `python -m scripts.p0a_data pin <尚不存在的目錄> <release_id>` 從目前 SQLite 唯讀取資料；新快照不保證與此結果相同。快照含精確座標，須保留在私人本機，勿提交或公開。工具不輸出地址、逐筆成交或座標。

## 口徑與核對

- 固定 release 的臺北市中山區、2022 年、`房地(土地+建物)`，只留可解析且大於零的有限申報單價。民國交易日期依七位數解析；無效日期與該年無效單價另計。
- 來源列先以 `(source_release_id, source_row_id)` 接來源關聯，再依 `location_key` 接定位；鍵重複時失敗。分母保留未定位列，但先排除無效單價；結果另列出排除無效單價前的範圍內筆數。僅 `address/matched` 納入價格與覆蓋率分子。
- 單位 NTD/m²。空季度 `n=0`、中位數 null；單一 release 並非完整年度市場資料，結果只是該 release 的已定位成交描述，不是估價或因果結果。歷史首次公開時間未驗證。

指定 release 的本機快照核對：release 如上；成交 Parquet SHA-256 `fb8945565f01d0e55e7a48b2303e983185484d2aee5efbab6f07fdfca8ed15f9`；geocode SHA-256 `706ca6027f96ed9345b7944f37b2fa6bccbeb41023fb5fd1ca78daaf5d85f597`；links SHA-256 `55581ecc23a817eea10d93b9458aa62b9c23af27320a12d71df8e7a2e03388d4`。符合條件 350 筆，address/matched 347 筆（99.14%）；四季 `(n, 中位數)` 為 `(1, 153780)`、`(3, 178743)`、`(11, 199933)`、`(332, 199378.5)`。重跑一致，並以獨立 Polars 過濾、join、分季聚合核對。樣本量低及 release 期間限制下不可解讀為全年市場趨勢。

```sh
uv run --with pytest python -m pytest -q tests/test_p0a_data.py tests/test_parquet_dbt_pipeline.py
```

## P0b 村里快照（與 P0a 切片分開）

`scripts/p0b_data.py build --output <不存在的目錄>` 讀取同一份 MOA 定位狀態與釘選的 LVR release，輸出 `transactions.parquet`（每個來源列一筆，含 `village_code` 與 `status`）、`villages.parquet`（WGS84 簡化多邊形）及 `manifest.json`。只有 `assigned` 列會帶村里代碼；其他狀態保留在分母。`app.p0b` 只讀取此目錄。P0a 的切片、快取與 HTML 不因此改變。
