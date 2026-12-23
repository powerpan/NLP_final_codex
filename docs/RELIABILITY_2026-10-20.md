# 驗收、交付核對與協作恢復

CSV 實測完成了程式交付，但暴露出幾個平台問題：摘要和文件正文的驗收對象混淆、planner 無法閱讀交付物、獨立審核只靠提示詞、格式修復重帶整段歷史，以及介面未區分可恢復過程與未解決失敗。這次修復適用於一般任務，沒有改寫舊 CSV 產物或歷史結果。

## 驗收以明確證據為準

`summary_contains` 檢查最終摘要，`artifact_contains` 檢查已提交文件正文。舊 `contains` 保留為摘要驗收的相容別名。文件名稱必須在已授權且提交的 artifact 中匹配；未交付的文件不能靠摘要宣稱存在。

`command` 必須執行 `python -m unittest`，預設至少一個測試。零測試、無法判讀數量或低於 `min_tests` 均不能通過。workspace 命令只能證明當時工作區的結果；要驗證發布後的固定內容，使用 `artifact_cases`，把實作和案例的 SHA-256 綁定到真正執行的結果。

`artifact_cases` 的實作選擇器使用 `artifact_id` 或 `artifact_name`，案例選擇器使用 `cases_artifact_id` 或 `cases_name`，每一組必須二選一。名稱只在本次最終提交的授權 artifact 中解析；同名多版本會拒絕驗收，避免默默選錯版本。這允許委派時指定尚未產生的交付名稱，不必先猜 ID 或額外建立驗證 Agent。

`artifact_reviewed` 檢查本任務是否按同一 hash 讀完文件，分頁讀取會合併覆蓋範圍。它證明閱讀覆蓋，不證明模型理解正確。每次驗收保存 `AcceptanceChecked`，回饋包含失敗對象、預期、實際證據和處理方式。修摘要的錯誤不再泛稱成文件缺失。

## planner 能核對正文和執行紀錄

新增 `read_artifact` 分頁閱讀、`read_delivery_evidence` 取得安全的伺服器驗收摘要，以及 `publish_text_artifact` 直接發布報告。證據包含 producer 真實的 `parent_id/depth/kind`，層級不用根據角色或執行階段猜測。讀取都遵守工作流和 artifact 授權；證據讀取不暴露其他任務的原始 stdout、私密推理或文件正文。直接發布可以附 `source_artifact_ids`，記錄來源 ID 與 hash，避免為抄寫整合報告再委派一個模型任務。

通用指令要求整合前核對重要規格、介面欄位、缺值行為、例子、未定義行為、測試編號和審核報告。有矛盾時記錄影響、採用的假設與決定者。reviewer 不能用程式實際行為反推契約，再刪掉不相符的案例；改預期或移除失敗案例必須引用規格或父任務裁決，保留原失敗與修改原因。這項品質要求仍需內容審核；平台沒有聲稱能自動判定任意自然語言規格是否正確。

## 獨立審核使用執行專用授權

發布實作時可將 reviewer 放進 `execution_grantees`，而不放進一般 `grantees`。委派盲審時用 `input_execution_artifact_ids` 明確指定實作；規格或測試資料則放在一般 `input_artifact_ids`。

盲審任務不載入同角色舊記憶、私密消息或會話歷史，也不能使用 Agent 協調、記憶或網頁工具取得旁路資訊。它只能讀取明確交給它的文件及自己發布的產物。模型想直接呼叫未提供的工具仍會被拒絕。

reviewer 自行產生 JSON 案例 artifact，再以 `run_artifact_cases(artifact_id, cases_artifact_id, function)` 測試。受測程式在一次性 Docker 容器記憶體中執行，不進入 reviewer 的工作區；預期答案留在控制面，回覆只含案例判定、數量和 hash，不返回原碼、stdout、traceback 或實際值。

目前黑箱介面支援單一 UTF-8 Python module 的公開函式，參數與回傳使用 JSON，例外按類名判定；不涵蓋任意 CLI、多檔專案或所有 I/O 行為。超出範圍要增加受控入口，不能退回把原碼交給聲稱盲審的角色。

## 截斷、格式與 token

單次輸出達上限時，在原 task 內最多續跑一次，且仍受原有 retry、calls、deadline 預算約束。保留已完成的工具觀察，加入明確續跑指示，不執行半截工具參數、不自動重做整份子任務。再截斷會如實失敗。

新工作流單次輸出預設上限由 8,192 調整為 16,384，為推理與交付保留空間；顯式設定和既有 workflow 保存的較低上限仍有效。上限提高不是使用量降低的證據，真實用量仍以 API 回報核對。

純 JSON 格式修復是一個獨立、無工具的請求，只帶待修最終文字、授權產物索引和格式回饋，不重送整個研究／工具歷史；該請求停用 thinking，主要任務維持原 reasoning 設定。完整原始 snapshot 保留。DeepSeek 官方文件說明無工具請求不需要回送 reasoning，而工具循環必須保留；正常工具循環仍保留全部 pairing 和 reasoning。[Thinking Mode](https://api-docs.deepseek.com/guides/thinking_mode/)

上下文壓力下仍可將舊網頁片段換成保存引用，但最新明確要求的讀取頁保留正文。重讀相同頁時保留最新正文、替換舊副本，避免新副本先被去重、舊正文又被壓縮後兩份都只剩指標。若連當前頁都放不下，就報上下文不足；原始紀錄和工具配對保持不變。

搜尋分頁回傳全部保存筆數 `returned_result_count`；`page_truncated`（相容欄位 `truncated`）只描述當次分頁，`stored_result_truncated` 才描述已保存供應商結果的截斷。`next_offset` 代表還有可讀的本地內容，不是網頁丟失或需要再次搜尋。

## FAIL 的含義

歷史失敗不刪除。若父任務重新委派替代工作，可提供 `supersedes_task_id`；伺服器只接受同工作流、同父任務下已失敗或逾時的直接子任務，並記錄 `TaskSuperseded`。只有明確替代鏈完成，畫面才標示已恢復；替代仍在執行、替代失敗及沒有證據連結分別呈現。

工具正常執行與測試結果分開。`run_tests` 的 operation 成功但 exit 1 會顯示測試不通過；黑箱案例亦按實際通過／失敗數呈現。修復／重試中的任務有自己的狀態說明。舊資料沒有替代關係，不能只看角色名稱就推測已恢復。

資料庫使用可重複的增量遷移加入執行授權，既有讀取權限和歷史紀錄保留。舊的終端程序需要退出並重新啟動才會使用新版程式。

## 驗證紀錄

離線回歸先重現問題再修正，涵蓋驗收對象、零測試、名稱歧義、授權、盲審旁路、格式修復、截斷續跑、取消競態和狀態呈現。實測使用獨立資料庫和已保存的 key，不改寫原 CSV 任務。

第一輪 `reliability-20261020-a` 整體 **FAIL**。父子孫、並行、搜尋與兩次抓取、交付全文閱讀、執行專用審核等檢查通過，但凍結的外部案例未通過。原因是測試輸入規格漏寫事件欄位名：coder 採用 `tool`，外部案例採用 `tool_name`。reviewer 保存探測失敗並揭露缺口，planner 也揭露未驗證限制；仍缺正式介面裁決，不能把局部案例成功當成完整契約通過。

因此保留第一輪失敗，不改外部案例遷就實作。第二輪將 `tool_name/status` 與缺值、別名規則寫入輸入規格，並加入通用審核指導，要求測試預期有契約依據。

第一輪也留下兩項實際修復證據：coder 最終 JSON 格式錯誤只用了 1,504 tokens 修復（input 1,027、output 477），沒有重做寫檔、發布或模型發起的測試；planner 只讀審核報告的 6,000／6,227 字元就提交，平台驗收拒絕並要求補讀剩餘 227 字元，之後才完成。

第一輪耗時約 126 秒、39 次模型呼叫、470,681 tokens（input 445,193、output 25,488；input cache hit 340,480）。這是特別設計的整合驗證，使用 low reasoning；與先前 CSV 題目及參數不同，不能直接用總量差異宣稱同品質下節省比例。

第二輪 `reliability-20261020-b` 的 **26 項機械驗收全部通過**，耗時約 140 秒：

| 項目 | 實際紀錄 |
| --- | --- |
| Agent 階層 | 5 個 WORK 全部完成；planner → researcher → reviewer 為真正三代；另有 coder 與直屬黑箱 reviewer |
| 並行 | researcher/coder 模型呼叫有 10 段實際重疊，單段最長約 2.14 秒 |
| 網頁 | 1 次官方 Search API 成功、2 次 Fetch API 成功；Search/Fetch 文件分別完整保存 4,250／1,385 bytes |
| 測試 | coder 11 個 unittest；黑箱 10 次案例執行（9 種不同輸入）；另一個 Docker 工作區執行 9 個凍結案例全部通過 |
| planner 核對 | 重要交付全文閱讀、伺服器驗收紀錄、同一實作 hash、裁決、報告 lineage 均驗證 |
| 過程錯誤 | 2 次 `INVALID_CASES`：JSON 包裝物件與額外 `name` 欄位；同一 reviewer 修正格式，預期值不變。另 1 次研究 Agent 最終 JSON 格式修復 |
| 資料與清理 | SQLite integrity 為 ok，無外鍵違反；本輪容器清理成功 |

工具格式說明與錯誤訊息已補上合法 JSON 陣列範例和允許欄位，沒有放寬驗收；介面分開標明歷史任務失敗、工具失敗、測試不通過與修復中。

第二輪用了 39 次模型呼叫、473,219 tokens：input 443,087（93.6%）、output 30,132；輸入快取命中 332,416（75.0%）。planner 137,031、researcher 124,553、兩個 reviewer 合計 163,574、coder 48,061。輸入仍占大部分，主要成本集中在研究、整合和審核的連續對話；這些觀察不能單獨證明新舊題目的品質相同或推算金額。

機械驗收通過沒有被當成報告每句話都正確。逐項對照發現第二輪報告仍把分頁誤寫成搜尋存檔截斷、把直屬黑箱 reviewer 誤稱第三層，並誤稱 S0 未定義缺欄／無關工具的處理先後。實際保存了完整 5 筆搜尋結果；S0 已寫明忽略順序。三組 API 欄位敘述與兩頁原文一致，但搜尋結果相關性不佳，不能用這輪已知 URL 抓取宣稱新聞搜尋品質已全面驗證。

因此補上伺服器階層 metadata、分頁與存檔範圍的明確欄位，以及通用報告核對要求；保留原始模型報告，不覆寫它來製造通過。最後的針對性複核以已保存的真實紀錄重播，不發出新的網頁請求。

第三輪 `reliability-20261020-c` 是上述誤讀的針對性真實模型複核，**11 項檢查通過**，約 26 秒、4 次呼叫、59,871 tokens。它正確核對 5 筆結果完整保存、分頁仍有剩餘內容、黑箱 reviewer depth=1、真正孫任務存在、10 次執行／9 種輸入，以及 S0 的處理順序。這輪只重播前一輪的真實保存紀錄，沒有新網頁請求，也沒有重新執行程式測試；模型對未交給它的證據保持「本次無法獨立核對」的界限。通過的是列明的事實欄位與執行約束，不是對全部自然語言評語的正確性背書。

最終離線完整回歸 **399 tests 通過**；另有真實 Docker、終端 PTY 與過程狀態檢查。本次付費驗證合計 82 次模型呼叫、1,003,771 tokens（包含第一輪失敗與後續複核），未估算金額。第三輪記錄的所有平台 source hashes 與收尾時一致。第一、二輪原始紀錄保留，最後少量介面措辭、工具說明與證據 metadata 改動由離線回歸及第三輪涵蓋，沒有重跑整套付費情境。

重現入口（請用新的目錄名稱，會使用保存的 key 並產生模型費用）：

```sh
.venv/bin/python scripts/live_reliability_check.py --run-dir data/live-tests/reliability-new
.venv/bin/python scripts/live_evidence_review_check.py \
  --source-db data/live-tests/reliability-20261020-b/live.sqlite \
  --run-dir data/live-tests/evidence-review-new
```

本地詳細證據位於 `data/live-tests/reliability-20261020-{a,b,c}/report.json`；這些資料庫與執行資料由 `.gitignore` 排除。這次沒有提交或推送 GitHub。
