# 農業部農地圖台：地號定位查核

2026-11-24。只查官方文件範例及使用者指定的測試地號；未跑批次、未將實測地號、座標、token 或 cookie 寫入本報告、測試 fixture 或 SQLite。

## 實測契約

| 動作 | 方法與位置 | 參數／結果 |
|---|---|---|
| 公開圖台 | `GET https://map.moa.gov.tw/farmland/survey.html` | 公開 HTML；[URL 說明](https://map.moa.gov.tw/farmland/data/url.html)記載 `ctss=地籍址`。本次一個冷啟動 `ctss` 未在觀察窗內送出地籍查詢，未將它當成可靠資料 API。 |
| 開啟「地籍定位」 | `GET https://coagis.colife.org.tw/land/api/Cadastralapi/GetVerList`、同路徑 `GetCountyList` | 前者無參數；後者帶 `ver`。兩者皆回 `isSuccess`、`Msg`、`other`、`MainWithSubs`。`other` 分別是 `{ID,版次,年度}`、`{County}` 的陣列。 |
| 提交「地籍址輸入」 | `GET https://coagis.colife.org.tw/arcgis/rest/services/CadastralMap/SOE/MapServer/exts/CoaRESTSOE/LandAddressToLocation_ring` | `LandAddress`、`LandVersion=113Dec`、`CodeVersion=113Dec`、`SpatialRefZone=本島`、`SpatialRefOutput=4326`、`f=json`，以及圖台自行送出的 `token`。自由文字表單送 `…2號`；使用者另觀察到圖台送 `…2-0`，尚未測試兩種輸入在不同地號是否等價。 |

兩個測試地號通過：全新、未登入的瀏覽器可經表單得到 HTTP 200、`Status: true`，地址尾綴從 `號` 改成 `地號`。回傳頂層為 `{Status,ReturnDescription,ExceptionMessage,ReturnResult}`。單筆 `ReturnResult` 欄位為 `ReturnLandAddress`, `ReturnPolygon`, `Return14SecNo`, `ReturnCenterX`, `ReturnCenterY`, `ReturnLargeLandNo`, `ReturnLandVersion`（皆字串；查到的版本欄可能空白）。`ReturnPolygon` 是內含 `rings` 的 JSON 字串，與 GeoJSON 不同。請求指定 WKID 4326，座標數值符合經度、緯度，實測兩筆無回傳 CRS 中繼資料；不可當作測量或坐標精度驗證。

同一官方範例，不帶 token、cookie 或圖台來源，使用全新瀏覽器請求 SOE：**HTTP 200，JSON `error.code: 499`／`Token Required`**。不得用 HTTP 200 判定成功。使用者瀏覽器另見 HTTP 304、`ETag`、`Vary: Origin` 與圖台限定的 CORS；304 是快取重新驗證，而非無 token 成功或冷請求的效能數據。未重放 token、仿造 Origin/Referer 或改動 TLS 驗證。

## ArcGIS 認證：現場證據與正式方式

對公開的 [Server Info](https://coagis.colife.org.tw/arcgis/rest/info?f=json) 發送一次不帶 credential 的 HTTPS GET，得到 HTTP 200、`fullVersion=11.5.0`、`isTokenBasedSecurity=true`、`tokenServicesUrl=https://coagis.colife.org.tw/arcgis/tokens/`、`shortLivedTokenValidity=60`，未得到 `owningSystemUrl`。依 [Esri Server Info 契約](https://developers.arcgis.com/rest/services-reference/enterprise/server-info/)，60 的單位是分鐘，描述伺服器短效 token 設定，**不是圖台內嵌 token 的實測壽命**。也不能用圖台 `AGS_ROLES` cookie 的 `Max-Age` 推算 query token 到期時間。

| Esri 正式方式 | 期限與使用條件 | 本站證據 |
|---|---|---|
| [ArcGIS Server `generateToken`](https://developers.arcgis.com/rest/services-reference/enterprise/generate-token/) | 對 token service 的 `generateToken` 以 HTTPS POST 傳授權帳密；`client` 可綁 `referer`、`ip` 或 `requestip`。回傳 `expires`（Unix epoch 毫秒）；預設 60 分鐘，最長時間由伺服器設定。到期由授權端重取。 | 推薦先向維護方確認此 Server token 流程及可存取 SOE 的帳號／client binding。已驗證 metadata，未呼叫發證動作。 |
| [OAuth app client credentials](https://developers.arcgis.com/documentation/security-and-authentication/app-authentication/client-credentials-flow/)／[Portal 的 server-token 交換](https://developers.arcgis.com/rest/users-groups-and-items/generate-token/) | OAuth 需註冊 app、核發 client credentials 與服務權限；以 token 回應的 `expires_in`（秒）為準。Portal 交換適用於註冊的 federated server，非任意 ArcGIS 主機。 | 版本號不證明本 SOE 接受 OAuth 或 Portal 核發的 token；未核實 federation/issuer。 |
| [ArcGIS API key](https://developers.arcgis.com/documentation/security-and-authentication/api-key-authentication/) | 需對應的 key credentials、服務／item 權限與設定的到期日；不同於有固定壽命的通用 Server token。 | 未核實本 SOE 接受 API key；不能假設一般 Esri key 可用。 |

目前只驗證圖台送 `token` query parameter，沒有驗證圖台 token 的 issuer、期限、client binding 或獨立客戶端適用性。直連只使用配置的憑證，不擷取圖台的 token 或 cookie。TLS 憑證驗證失敗時停止，不當成可重試的網路錯誤。

## 使用限制與取捨

- 圖台開場聲明：受著作權保護的內容，除合理使用外，應取得權利人同意或授權；資料僅供參考，不能作為證明或主張。這不等於所有圖資可批次留存，也不等於禁止單筆查詢。
- 已查看公開圖台說明及 [TALIS 入口](https://talis.moa.gov.tw/talis/)；未查到 SOE 批次契約、可留存條件、配額或公布的頻率上限。實測成功回應未見限流標頭，不代表無限流。圖台 `/robots.txt` 為 404；後端 robots 未核實。TALIS 公布客服 `(04) 2263-8826`，可先詢問正式直連方式、授權、配額和留存。
- **不以瀏覽器操作做正式批次。** 即使重用頁面，首次載入與定位仍會觸發多個圖層及瓦片請求；限制地號查詢間隔不等於能限制這些底圖流量。若取得正式直連契約或可授權下載的地籍資料，優先用單次 HTTP 查詢或本機 join。

## 直連 adapter（預設 dry-run）

[`scripts/moa_http_transport.py`](../scripts/moa_http_transport.py) 負責 HTTPS GET、credential 注入與標準化 HTTP 回應；依 R 客戶端範例對上述地號端點送出 `Origin`、`Referer`，`Host` 由 URL 產生。獨立的[門牌長跑服務](overnight-address-geocoding.md)也沿用此 transport。[`scripts/geocode_moa_parcels.py`](../scripts/geocode_moa_parcels.py) 負責組地籍參數、確認 `ReturnDescription=回傳查詢地籍`、驗證 polygon、快取、checkpoint 和斷路。直連不啟動瀏覽器。CSV 欄位是 `parcel_address`；仍使用本島 `113Dec`／WKID 4326，未自動跟進版次。

```sh
cp -n .env.example .env
chmod 600 .env
# 用編輯器在 .env 設定 MOA_API_TOKEN
uv run --locked python -m scripts.geocode_moa_parcels --input data/geocoding/pilot.csv
uv run --locked python -m scripts.geocode_moa_parcels --input data/geocoding/pilot.csv --execute
uv run --locked python -m unittest discover -s tests -p 'test_geocode_moa_parcels.py' -v
```

設定優先序：CLI 參數 > process 環境變數 > 專案根目錄 `.env` > 程式預設。無 `--execute` 時只驗證 CSV 和去重，不讀 `.env`、不寫快取、不連網。

單筆 Python 呼叫（不建立 SQLite、不排程）：

```python
import logging
from scripts.geocode_moa_parcels import get_land_serial_no_geometry

logging.basicConfig(level=logging.INFO)
result = get_land_serial_no_geometry(
    "臺北市萬華區青年段二小段 0018-0000 地號", "113Dec",
)
```

`public-map` 使用已安裝的 `playwright-cli` 開啟單次公開圖台查詢，不讀 `.env` 或複用圖台憑證。實測這筆地號正常回傳；迴圈或批次不使用此模式。若服務提供可直連的 credential，省略 `access`（`direct`）會讀專案 `.env`，用現有 HTTP 直連；沒有自動切換。`public-map` 只接受圖台實際請求的版次與指定值一致。

回傳 `wkid`、`center`、ArcGIS `geometry.rings`（不是 GeoJSON）、`return_land_address`、`return_14_sec_no`。只在服務明確回報成功且結果陣列為空時回傳 `None`。認證、傳輸、解析失敗與結果不唯一均拋錯；runtime log 記錄結果分類及耗時，不包含地址、座標或 token。

| `.env` 設定 | CLI 覆寫 | 預設 |
|---|---|---|
| `MOA_API_TOKEN` | 無 | 必填 |
| `MOA_API_TOKEN_MODE` | 無 | `query`；另支援 `bearer`、`esri` |
| `MOA_API_ENDPOINT` | `--endpoint` | 上述 SOE 端點 |
| `MOA_API_TIMEOUT` | `--timeout` | 20 秒（socket timeout） |
| `MOA_BATCH_SIZE` | `--batch-size`／`--limit` | 每次 1 筆未有快取的查詢 |
| `MOA_REQUEST_INTERVAL` | `--interval` | 3 秒（全批次共用） |
| `MOA_CONCURRENCY` | `--concurrency` | 同時 1 筆在途 |
| `MOA_COOLDOWN` | `--cooldown` | 300 秒 |
| `MOA_FAILURE_THRESHOLD` | `--failure-threshold` | 連續 2 次失敗後冷卻 |

- 端點須為 HTTPS，URL 不帶帳密、query 或 fragment；程式會加地籍查詢參數。`.env` 被 Git 忽略。程式不記錄 credential 或完整請求 URL；`query` 模式的 URL 仍可能被服務端或代理記錄。若端點支援 header，可用 `bearer`（`Authorization: Bearer`）或 `esri`（`X-Esri-Authorization: Bearer`）。程式不跟隨 redirect、不換 token、不重試。
- 原端點續用 `data/geocoding/moa-parcels.sqlite3`，自訂端點的結果和斷路狀態分開存放。HTTP status 和 ArcGIS `error.code` 分別解析，即使 HTTP 為 200 也會識別 `498`（`credential invalid`）、`499`（`credential required`）。修正 credential 後，下一次可加 `--reset-auth-block` 解開同端點的本機 access block，不會清除獨立的冷卻。遇到 `429/503` 停派新請求並遵守 `Retry-After` 及本地冷卻；已在途的成功結果仍逐筆寫入。中斷時保存未決狀態，下次先冷卻。
- 單元測試和 loopback mock HTTP 整合測試涵蓋設定覆寫、兩層錯誤碼、限流、重導拒絕、並行斷路和快取續跑。不需 credential 或對外連線。

## 全量服務監控

從 repo 根目錄執行：

```sh
watch -n 30 'systemctl --user show house-pricing-moa-history.service -p ActiveState -p SubState -p Result -p NRestarts; .venv/bin/python -m scripts.moa_history_health'
journalctl --user -u house-pricing-moa-history.service -f
```

- `Checkpoints` 應持續增加。`failures` 是未被歸為單筆待審的連續失敗次數，`retry_in` 是目前退避剩餘時間；`access_blocked=yes` 時查 journal 的認證／拒絕原因。若服務仍在跑、沒有退避且數分鐘沒新增 checkpoint，查 journal；Parquet 匯出要等佇列完成。
- `Recent ... outcomes` 顯示最近最多 50 筆已存結果的狀態分布；`review`、`no_match` 或 `rejected` 持續偏高時應查原因。單筆 provider rejection 存為 `rejected`；回應 `Status=true`、無例外訊息且結果為物件清單，但描述不符時，存為 `review`，不存座標或圖形。這兩種都繼續查下一筆，連續達 failure threshold 則先冷卻再續跑。認證、限流、傳輸或其他契約錯誤仍受原有保護。Polygon 檢查從同一批取 `matched`，檢查版次、WKID、座標範圍、閉環與非零面積。這是結構抽查，不驗證拓樸或地籍精度。
- 報表唯讀查詢 SQLite，不讀取憑證或發網路請求。長跑期間可用 `df -h data/geocoding` 檢查空間。
