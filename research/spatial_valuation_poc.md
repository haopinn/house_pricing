# 雙北行政區尺度 kernel / kriging 估價 PoC

**執行日期：**2026-11-24

**狀態：**探索性回測，非逐筆座標或連續價格面模型。

## 結論

在雙北、同一批 2,449 筆測試成交上，**kernel 與 ordinary kriging 修正都改善了不含行政區效果的 Ridge hedonic 基準**；但兩者都沒有勝過直接加入行政區的 Ridge 或 Extra Trees。Kriging 雖優於本次固定參數的 kernel，其 variogram 相關範圍 6 個月中有 5 次碰到設定的 160 km 上界，剩下一次為 97 km；主要點對距離卻不到 40 km，空間範圍並未可靠識別。**因此這次不支持採用 kriging，也不代表其永遠不如樹模型。**

| 模型 | 筆數 | MAE（元／坪） | 中位數絕對誤差（元／坪） | 偏差：預測 − 實際（元／坪） |
|---|---:|---:|---:|---:|
| Hedonic Ridge，不含行政區效果 | 2,449 | 158,770 | 121,685 | +40,208 |
| 同一 Ridge ＋空間 kernel 殘差 | 2,449 | 143,170 | 109,103 | +17,468 |
| 同一 Ridge ＋時空 kernel 殘差 | 2,449 | 143,201 | 108,923 | +15,958 |
| 同一 Ridge ＋ ordinary kriging 殘差 | 2,449 | 125,760 | 90,766 | -33,807 |
| Ridge ＋行政區 | 2,449 | 108,203 | 77,406 | +33,799 |
| Extra Trees ＋行政區 | 2,449 | 92,858 | 60,527 | -6,441 |

相較不含行政區的 Ridge，空間 kernel MAE 低約 9.8%，kriging 低約 20.8%；但 kriging 的 MAE 仍比行政區 Ridge 高約 16.2%，比 Extra Trees 高約 35.4%。表中是**樣本外點估計誤差**，不是訓練集擬合優度，也不是已校準的成交價區間。固定空間 kernel 與加入時間衰減的版本幾乎沒有差異；這不代表其他時間頻寬也沒有用。

| 測試月 | 筆數 | 無行政區 Ridge | 空間 kernel | 時空 kernel | Kriging | 行政區 Ridge | 行政區 Extra Trees |
|---|---:|---:|---:|---:|---:|---:|---:|
| 2026-03 | 572 | 165,836 | 151,660 | 151,237 | 132,226 | 121,913 | 101,873 |
| 2026-04 | 580 | 148,874 | 136,521 | 136,548 | 124,280 | 102,351 | 95,534 |
| 2026-05 | 551 | 145,853 | 130,670 | 130,693 | 118,409 | 101,192 | 86,533 |
| 2026-06 | 404 | 171,906 | 156,662 | 156,872 | 136,407 | 107,346 | 97,375 |
| 2026-07 | 275 | 164,299 | 143,337 | 143,746 | 117,879 | 108,416 | 78,445 |
| 2026-08 | 67 | 188,440 | 148,998 | 150,381 | 111,983 | 103,791 | 76,671 |

單位皆為元／坪，採 `單價元平方公尺 × 3.305785`。8 月只有 67 筆，可能揭露不完整，不宜解讀成穩定市場表現。雙北數字不可直接與先前全台 5,723 筆 PoC 比較。

## 資料、尺度與方法

- 沿用 `baseline_valuation_poc.py` 的住宅大樓、不含車位、住家用、單價及移轉面積為正 cohort；取 2023-01 至 2026-08 的雙北，合計 28,671 筆。每一季目前只有一個歷史快照；腳本遇到同季多個版本會拒絕執行，避免不小心堆疊修訂版本。
- 本機 NLSC 村里界（`data/reference/nlsc/village_boundaries/1150817-39a62d1208a8/villages-epsg3826.parquet`）依縣市、鄉鎮市區及官方區碼合併成 41 個行政區幾何。資料 CRS 為 EPSG:3826，並以 manifest 中的 SHA-256 驗證檔案。取合併多邊形的幾何中心，只作**行政區聚合殘差的代表位置**，以公里計算區與區之間的距離。它不是任何房屋或成交的座標；本結果不能推論區內價差或產生細網格價格面。
- 雙北 cohort 的行政區名稱均能對應這版界線；2,449／2,449 測試列有對應行政區支持。這是**名稱 join 覆蓋率**，不是門牌、座標或村里匹配率。
- 共同基準為 Ridge：只用縣市、面積、由完工年月推算的屋齡及缺漏旗標、房數、月份與線性月份趨勢；不提供區名。行政區 Ridge／Extra Trees 對照另外加入區名，其餘特徵和訓練／測試資料相同。Extra Trees 使用 100 棵樹、固定亂數種子；並非對相同樣本重新執行 PyCaret 的模型選擇流程。
- 每個測試月以月初往前 3 個月當交易日截止，測試標籤不參與訓練、殘差、variogram 或頻寬設定。以截止前 6 個月逐月產生殘差：每月殘差來自**只用該月之前至少 3 個月資料訓練**的 Ridge 預測。這些往前樣本外殘差先彙成行政區 × 月（至少 5 筆），不把每筆成交設成區中心的觀測點。
- 空間 kernel 以殘差聚合筆數及 `exp(-區域代表點距離 / 10 km)` 加權，30 km 外權重為零；時空版本再乘 `exp(-月份差 / 6)`。頻寬是本次預先固定、**未在測試集調整**，因此不宣稱已找到最佳 kernel。若附近支持少於 20 筆，退回不加修正的 hedonic；本次測試兩個 kernel 均無退回。
- Ordinary kriging 將 6 個月殘差再加權彙總至各行政區，依區際殘差半變異數配適帶 nugget 的 exponential variogram，再進行普通 kriging 殘差修正。同樣對附近支持少於 20 筆的區域退回 hedonic；本次測試無退回。這是**行政區層級 spatial kriging**，不是逐筆成交座標上的 regression kriging，也沒有時空 kriging。
- 每月 variogram 使用 29–31 個有資料的行政區；距離 0–5、5–10、10–20、20–40 km 的點對分別約 32–34、100–109、190–220、83–101 對；40–80 km 僅 1 對。每個回測窗高度重疊，不能把六次結果當六個獨立實驗；擬合範圍撞上界或超出主要點對距離也使其難以識別。

## 限制與後續

1. 歷史資料沒有每筆首次公開時間；3 個月交易日間隔是近似，**不保證那些交易或修訂在當時已公開**。跨季重複／修訂仍未完整處理。完工日期等欄位在估價當時可取得的時點也須確認。
2. 使用 2026-08-17 的界線回看較早月份，歷史界線與行政區名稱變化未驗證；不等同當時可見的地理版本。中心點在大型或不規則行政區可能不代表交易密集處，區際歐氏距離也忽略山脈、河流及生活圈等障礙。
3. Ridge 不含行政區時較弱，空間殘差可吸收未建模區域價差；不能把相對該模型的改善全部歸因於對逐筆空間連續性的掌握。Ridge、Extra Trees 都未調參，kernel、variogram 與殘差視窗的選擇也僅為一組實驗。
4. 目前僅比較 MAE、中位數絕對誤差與偏差；沒有模型預測區間、有效成交坐標、價格面、空間 holdout 或按價格帶／稀疏度的表現。Kriging 方差不能直接解讀為單筆成交預測區間。
5. 下一步：先取得合法使用且經抽樣驗證的少量逐筆座標；在同一批匹配成交上，對照同特徵 hedonic、訓練窗內選參數的時空 kernel 與 variogram 穩定後的 regression kriging，另做空間 holdout 及樣本外區間校準。

## 重跑與驗證

未修改專案 `pyproject.toml` 或既有 `.venv`；實跑環境為獨立 `/tmp/house-pricing-spatial-poc`、Python 3.11.18、Polars 2.1.0、NumPy 1.26.4、SciPy 1.11.4、pandas 2.1.4、scikit-learn 1.4.2、Shapely 2.1.2。固定主要版本但**沒有完整依賴 lock**，`/tmp` 也可能被清除。

```bash
# 若 /tmp 環境已清除，在專案根目錄重建；需已安裝 Python 3.11 與 uv。
uv venv --python 3.11 /tmp/house-pricing-spatial-poc
uv pip install --python /tmp/house-pricing-spatial-poc/bin/python \
  'polars==2.1.0' 'numpy==1.26.4' 'scipy==1.11.4' 'pandas==2.1.4' \
  'scikit-learn==1.4.2' 'shapely==2.1.2'

OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 \
  /tmp/house-pricing-spatial-poc/bin/python -m unittest research.test_spatial_valuation_poc -v
OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 \
  /tmp/house-pricing-spatial-poc/bin/python research/spatial_valuation_poc.py \
  --summary-json /tmp/house-pricing-spatial-poc/summary.json
```

實驗程式匯入未追蹤的 `research/baseline_valuation_poc.py` 以沿用 cohort。JSON 僅保存總計、每月指標、variogram 與來源版本，沒有地址、逐筆成交預測或房屋座標。測試包含嚴格時間截止、同季多版拒絕、kernel／kriging 的常數場及遠距回退、variogram 點對與 target 不進特徵。
