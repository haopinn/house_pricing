# P0b 落釘問答的本機 Qwen PoC

2026-12-14｜節點⑦ Agent Runtime、⑨ Agent Eval｜M02 的 P0b 落釘問答

Qwen 3.5 4B 可在本機 GPU 接入落釘問答。目標是全面替換 GPT-6 Luna。事前未設定上線門檻，以下按每輪意圖、拒答原因與完整查詢狀態計分。

加上分流與程式校驗後，現行題庫 54 輪中 53 輪全對，Luna 50 輪。分類耗時中位數 1.60 秒，Luna 6.19 秒。三份題庫都在調整時看過，全面替換仍未驗收，見[限制](#限制)。

## 分流與程式校驗後的結果

2026-12-14 以最終版[本機解析器](../app/qwen.py)（`run_qwen_poc --guarded`）各跑一次。題庫、評分與 `merge` 模式同[下方配對比較](#僅調整提示詞時的配對比較)。Luna 欄沿用同日結果，未重跑。[逐輪結果](../evals/text_to_sql/results-2026-12-14-qwen-luna.csv)的 `guarded_result`、`guarded_ms` 欄是本版。

| 項目 | 分流＋校驗 Qwen | 僅調提示詞 Qwen | GPT-6 Luna |
|---|---:|---:|---:|
| 全部 | 53／54（98.1%） | 40／54（74.1%） | 50／54（92.6%） |
| 單輪 | 29／29 | 22／29 | 26／29 |
| 多輪中的各輪 | 24／25 | 18／25 | 24／25 |
| 整段對話都對 | 5／6 | 3／6 | 5／6 |
| 圖表題，含追問 | 14／15 | 9／15 | 12／15 |
| 正確拒答且原因正確 | 6／6 | 6／6 | 6／6 |
| 分類耗時 p50、p95 | 1.60、2.54 秒 | 1.76、2.66 秒 | 6.19、10.49 秒 |

按案例 ID 和輪次配對：50 輪兩邊都對，3 輪只有 Qwen 對（`user-06`、`chart-04`、`chart-07`），沒有只有 Luna 對的輪次，1 輪都錯。Luna 計時含每輪 Pi 啟動，Qwen 使用已載入的服務，兩邊都排除資料查詢。約 3.9 倍的差距不全是推理速度。

唯一失分是 `C-chart-follow-up` 第 1 輪「畫這個行政區的年度單價走勢」的 `months`，Luna 同樣失分。題目只指定年度粒度，沒有期間。題庫預期 60 個月，程式沿用預設的 2017 年起。2026-12-15 使用者決定未指定期間時一律從 2017 年起，題庫改為這一輪不改期間。上表保留當時的評分。

### 追加合成題

為檢查校驗規則是否只適用原題庫，另寫兩組合成題，格式與原題庫相同，由 `tests/test_golden.py` 檢查一致性。

| 題組 | 題數 | 首測 | 最終版 |
|---|---|---:|---:|
| [qwen_checks](../evals/text_to_sql/qwen_checks.json) | 10 單輪、12 輪對話 | 11／22（早期提示詞版，此後持續用於調整） | 22／22 |
| [qwen_recheck](../evals/text_to_sql/qwen_recheck.json) | 6 單輪、6 輪對話 | 10／12（分流＋校驗版） | 12／12 |

`qwen_recheck` 較晚才寫。首測失分是 `fresh-2` 的「半公里」半徑與 `fresh-3` 的本區價差意圖，修正後才全對。

### 端到端，合成資料

2026-12-15 以 FastAPI TestClient、合成成交與已載入的本機 Qwen 執行 `app.p0b.main(["--local-qwen"])`。腳本為暫存檔，未進 repo。下列項目都通過，過程中 Pi 呼叫 0 次。

- 頁面標示本機解析，村里兩個固定按鈕可用。
- 五輪對話：概況、改五年、只看大樓、換釘、預算。換釘後半徑維持 1 公里。
- 行政區價差、預售估價。
- 近五年單價折線圖附 SQL，追問預測時拒答且條件不變。

全套 pytest 482 項及 114 個子測試通過。

### 限制

- 三份題庫都在調整時看過。53／54、22／22、12／12 不代表未見問題的可靠性。
- 同一程式隔天重錄，golden 為 52／54，見[回歸防護](#回歸防護ci-回放與本機重錄)。至少有一輪結果會跨日改變。補上「屋型不限」校驗後為 54／54。
- 校驗以正規表達式比對本輪文字。沒出現對應詞的條件修改會被忽略，改沿用舊條件。半徑只接受 500 公尺與 1 公里，其他距離會要求重新指定。
- NOT_RUN：未參與調整的獨立題庫、正式資料的整段對話、瀏覽器操作、併發負載（服務以 `--parallel 1` 啟動）。
- 全面替換 Luna：未驗收。預設仍用 Luna，本機模式只在加 `--local-qwen` 時啟用。

## P0b 本機模式

先在一個終端執行 `qwen35-server`。在另一個終端從專案根目錄啟動測試實例。下例使用本機已有的估價模型與歷史資料清單。

```sh
.venv/bin/python -m app.p0b --local-qwen --port 8011 \
  --hedonic data/hedonic/single-2026-12-14.json \
  --history data/parquet/moi_lvr/p0b_history.json
```

頁面會標示「問題由本機 Qwen 解析」。這個開關只在 P0b 啟動時設定。村里固定問題直接讀取已驗證的按鈕 ID。落釘問答的 LangGraph `interpret` 步驟使用[本機解析器](../app/qwen.py)，服務離線時回報錯誤，無雲端備援。

- 一般問答和圖表採用各自的提示詞與結構約束。一般查詢無法產生圖表規格。兩條路徑都只呼叫模型一次，最後通過相同的 `Patch` 驗證、狀態合併和查詢工具。
- 合併前按本輪文字檢查可修改的條件。程式區分查詢期間、屋齡和時間粒度，核對半徑與單位，保護未指定的軸及其他圖表欄位。
- 程式依原句核對成屋、預售、租金與已申報租約。多個市場或否定表達不明確時要求重新指定。區域報酬率散點圖沿用成屋配對租約的工具規則。

### 回歸防護：CI 回放與本機重錄

GitHub CI 沒有 GPU，所以 [`tests/test_qwen_replay.py`](../tests/test_qwen_replay.py) 回放錄好的本機 Qwen 回覆，經同一套校驗、合併和題庫評分，不連網。[fixture](../evals/text_to_sql/qwen_replay.json) 以整個請求 body（提示詞、訊息、schema、取樣參數）的 sha256 為索引，只存驗證後的 Patch 欄位，不存題目或回應原文。基準是三份題庫中「3 次都對」的輪次，這些輪次在 CI 不得失敗。

- 只改校驗或合併程式時，CI 會列出退步的輪次。
- 改了提示詞、schema、取樣參數，或前一輪條件變了，請求 body 會跟著變，CI 會列出「沒有錄製的回覆」，要求重錄。程式錯誤造成後面輪次的條件改變時也會落在這一類，因為只有真模型能判斷結果。
- 換模型檔或 llama.cpp 版本不會改變索引，要手動重錄。

重錄要先啟動 `qwen35-server`。指令會把三份題庫各跑 3 次，約 7 分鐘：

```sh
.venv/bin/python -m evals.text_to_sql.qwen_replay            # 有舊基準輪次失敗時不寫檔，exit 1
.venv/bin/python -m evals.text_to_sql.qwen_replay --accept   # 確認要放寬基準時才用
```

2026-12-15 第一次錄製，程式與前一天驗證時相同。golden 為 52／54、qwen_checks 22／22、qwen_recheck 12／12，3 次完全一致，共 86 輪列入基準。比 2026-12-14 的 53／54 多錯 `C-corrections` 第 4 輪「改回 1 公里，屋型不限」：模型只回傳半徑，沒有回傳屋型，校驗只能刪掉沒有依據的改動，補不回漏掉的改動。

同一請求直接重送 10 次都一樣，包含關閉 prompt cache、先送其他請求、重啟服務。模型檔、llama.cpp、啟動腳本與驅動都沒變，原因未查明。因此「同一天連跑 3 次」只測得到同一個服務內的穩定度，測不到跨日差異。

同日加了「屋型不限」校驗，從原句補回三種屋型，這是唯一會補欄位的校驗。另把題庫 `C-chart-follow-up` 第 1 輪改成不改期間，沿用 2017 年起的預設。重錄沒有退步：golden 54／54、qwen_checks 22／22、qwen_recheck 12／12，3 次一致，基準由 86 輪增至 88 輪。三份題庫都在調整時看過，這不代表新問題的可靠性。

### 改用 pydantic-ai 與 pydantic-evals（2026-12-15）

[`app/llm.py`](../app/llm.py) 的 `classify` 經 pydantic-ai 呼叫模型。本機 Qwen 走 OpenAI 相容介面；Luna 由 `PiModel` 包住 Pi CLI，沿用 Pi 的登入。pydantic-ai 2.81 也有 OpenAI Codex OAuth provider，但要另外登入並由本程式保存 token，所以沒有採用。

- 回覆不符 schema 時重試 1 次，兩個模型都適用。
- 本機 Qwen 的回覆若經原句校驗後會改變合併條件，就把應改的欄位附在回饋裡再問 1 次，之後仍套用同一套校驗。使用者問題本身無法回答（半徑不是 500 或 1000、期間超出範圍、同時指定兩種市場）仍回 422，不重試。
- 關掉 pydantic-ai 的每日版本檢查與首次執行橫幅，服務不對外連線。

和舊的手刻請求相比，有兩處修正：

- pydantic-ai 在重試回饋前會多送一則 system 訊息說明框架標記，Qwen 的對話模板只接受開頭一則 system 訊息，回 HTTP 500。設 `framing_announcement="never"` 後不再加送。第一次重錄因此只有 golden 33／54。
- 嚴格 schema 轉換會把所有選填欄位改為必填。Qwen 在這個語法下對「平均」不再填 `chart.stat`，`new-06` 與 `fresh-4` 失分。改用 `strict=False`，送出 pydantic 原本的 schema。

剩下的差異是 system 提示詞去掉結尾換行、多送 `stream: false`，以及 `response_format` 的 `strict` 為 false。`tests/test_llm.py` 固定住請求內容。

平價結果，同一服務連跑 3 次：golden 54／54、qwen_checks 22／22、qwen_recheck 12／12，結果一致，88 個基準輪次都保留。88 輪中 21 輪（可查輪次的 28%）觸發一次衝突重試。golden 分類耗時 p50 1.77 秒、p95 4.62 秒（改用前 1.60、2.54 秒），重試主要拉高 p95。

評測改由 pydantic-evals 執行：每份 JSON 題庫在載入時轉成 `Dataset`，一題單輪或一段對話是一個 Case，evaluator 為「每輪都對」與逐輪正確率，`max_concurrency=1`，task 出錯直接中止不計分。新 runner 回放舊 runner 錄的 fixture，88 輪全過；用新 runner 重錄，回覆與基準完全相同。

Luna 平價：經 pydantic-ai 的 `PiModel` 跑一次現行 54 輪，50／54，與 2026-12-14 相同（[結果](../evals/text_to_sql/results-2026-12-15-luna-pydantic-ai.json)）。Pi 收到的提示詞與舊路徑相同。逐輪有差異：`C-chart-follow-up` 第 1 輪因題庫改為 2017 年起而轉對，`user-06` 轉對；`C-corrections` 第 2、3 輪轉錯，「不要公寓，改看大樓」被讀成大樓加華廈，是 2026-12-10 已記錄的 Luna 判讀差異。同日稍早一次 54 輪全數失敗，使用者判斷是 Codex 額度用完，額度恢復後重跑。

### 重跑本機評測

在 `qwen35-server` 載入權重後執行，每次指定新輸出檔名。

```sh
.venv/bin/python -m evals.text_to_sql.run_qwen_poc --guarded --output /tmp/p0b-guarded.json
.venv/bin/python -m evals.text_to_sql.run_qwen_poc --guarded --golden evals/text_to_sql/qwen_checks.json --output /tmp/p0b-checks.json
.venv/bin/python -m evals.text_to_sql.run_qwen_poc --guarded --golden evals/text_to_sql/qwen_recheck.json --output /tmp/p0b-recheck.json
```

## 僅調整提示詞時的配對比較

2026-12-14，以同一份 [54 輪題庫](../evals/text_to_sql/golden.json)和 `run_eval` 的 `merge` 模式比較。兩邊各跑一次，按案例 ID 和輪次配對。40 輪兩邊都對，10 輪只有 Luna 對，4 輪都錯。完整狀態全對率相差 18.5 個百分點。[逐輪結果](../evals/text_to_sql/results-2026-12-14-qwen-luna.csv)以 `ok` 表示全對，失分時列出有差異的欄位。

| 項目 | 優化版 Qwen 3.5 4B | GPT-6 Luna |
|---|---:|---:|
| 全部 | 40／54（74.1%） | 50／54（92.6%） |
| 單輪 | 22／29 | 26／29 |
| 多輪中的各輪 | 18／25 | 24／25 |
| 整段對話都對 | 3／6 | 5／6 |
| 圖表題，含追問 | 9／15 | 12／15 |
| 正確拒答且原因正確 | 6／6 | 6／6 |
| 分類耗時 p50、p95 | 1.76、2.66 秒 | 6.19、10.49 秒 |

兩邊 54 輪都通過格式驗證。Luna 使用現行 Pi 路徑。Qwen 沿用下方本機設定，將欄位定義放入系統提示詞，補上拒答、期間和市場規則，區分第一輪與追問，將問題放在最後。兩側都計入各自的呼叫與驗證開銷，Luna 含每輪 Pi 啟動，Qwen 使用已載入的服務。計時排除資料查詢。Qwen 調整時已看過這組題目，成績只反映這次應用流程。

### 10 輪差距如何影響回答

用合成成交資料，經 `/api/ask` 重跑 Qwen，與題庫預期條件經同一查詢程式產生的回答比較。以下複查不改動原始分數。

- `D-interruptions` 第 1–4 輪。Qwen 把行政區價差問題當成圖表要求，首輪改為追問。錯誤狀態延續四輪，前三輪文字有差異。第四輪正確拒答，但留存條件仍有錯。
- `A-five-turns` 第 4–5 輪。「那這裡呢？」使半徑從 1,000 公尺縮為 500 公尺，合成樣本由 4 筆變 3 筆，連帶影響下一輪預算查詢。
- `presale-01` 將預售屋當成成屋，進入補問屋齡流程。
- `chart-01`、`chart-05`、`chart-06` 三題。第一題的統計欄位寫法不同，第二題重跑時條件一致，兩題的 SQL、圖表與文字都符合預期。第三題改為追問，未出圖。

因此這 10 輪複查中有 7 輪的回答文字與預期不同。這是對 Qwen 失分的診斷。Luna 只評測到查詢條件，兩邊都未做正式資料的完整對話比較。

## 初次評測

在 `asus-lab` 的 RTX 3060 Laptop（6 GiB）上，使用既有 `qwen35-server`、llama.cpp `b12756` 和 Qwen3.5-4B Q4_K_M。模型載入後，`nvidia-smi` 顯示 llama-server 使用 4,206 MiB GPU 記憶體。

一次跑完[現行題庫](../evals/text_to_sql/golden.json)的 29 題單輪及 6 段、共 25 輪對話。沿用 P0b 提示詞、Pydantic `Patch`、狀態合併與題庫評分，只在 PoC 進程內將分類呼叫換成本機服務。推理關閉 thinking，使用 JSON Schema 約束，temperature 0.2、presence penalty 0、seed 42、最多 512 個輸出 token。

| 驗收 | 結果 |
|---|---|
| GPU 載入與本機推理 | PASS，54／54 輪通過 `Patch` 驗證 |
| 意圖與完整查詢狀態 | FAIL，33／54 輪全對。單輪 22／29，多輪 11／25 |
| 圖表題 | FAIL，9／15 輪全對，包含 4 輪圖表追問 |
| 拒答題 | FAIL，3／6 正確拒答。三輪把其他地點或租售走勢比較判成可查 |
| FastAPI `/api/ask`，合成資料 | PASS 房價概況、行政區年度折線圖、預測拒答。FAIL 屋型追問、總價直方圖案例 |
| 問答、圖表與查詢回歸 | PASS，72 項 |

54 次模型呼叫的 p50 為 2.10 秒，p95 為 2.99 秒，最慢 3.22 秒。計時含 loopback 請求與驗證，排除模型載入與資料查詢。多輪沿用模型實際產生的狀態，前一輪錯誤可能延續。

與 2026-12-10 Luna 的 [39 輪留存結果](../evals/text_to_sql/results-2026-12-10-kinds.json)按題目文字、案例 ID 和輪次配對。原版 Qwen 全對 24／39，調整後的 Qwen 和當時的 Luna 都是 31／39。舊版 Luna 缺少圖表選項，預設期間也是 60 個月，現行版預設從 2017 年起。

## 重跑原版 Qwen

先手動啟動既有的 `qwen35-server`，再從 repo 根目錄執行。指定新的輸出路徑，結果只保留案例 ID、輪次、意圖、錯誤欄位和耗時等評分資訊。

```sh
.venv/bin/python -m evals.text_to_sql.run_qwen_poc --output /tmp/p0b-qwen-results.json
```
