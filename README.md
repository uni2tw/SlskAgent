# SlskAgent

本機 REST API。Python 3.8，aioslsk 1.3.2。請在解壓縮目錄執行。建議使用獨立虛擬環境，避免影響 OCR 專案。

## 先試離線示範

開啟 PowerShell 視窗一。

    py -3.8 -m venv .venv
    .\.venv\Scripts\python.exe -m pip install -r requirements.txt
    .\.venv\Scripts\python.exe server.py --demo --allow-download

開啟同一個目錄下的第二個 PowerShell 視窗。agent.py 只需標準庫，會自動讀取 agent.token。

    py -3.8 agent.py search "Sample Band Blue Sky" --artist "Sample Band" --title "Blue Sky"
    py -3.8 agent.py search "Sample Band Blue Sky Live" --artist "Sample Band" --title "Blue Sky"

示範永遠使用固定四筆虛構資料，不連 Soulseek、不建立帳號、不下載。將下列 SID 換成回傳的 search_id，CID 換成同次搜尋的完整 candidate_id。

    py -3.8 agent.py results SID
    py -3.8 agent.py recommend SID CID "歌手與歌名符合，未標示其他版本"
    py -3.8 agent.py recommend SID none "沒有符合的版本"

視窗一會顯示推薦。在視窗一輸入完整 CID 按 Enter，再輸入 YES 可模擬確認。取消請輸入 NO。Ctrl+C 停止服務。

## 正式使用

首次啟動正式模式會產生 account.json 並嘗試登入。沿用舊帳號可先複製原本的 account.json 到本目錄。避免與另一個相同帳號的 client 同時登入。只搜尋請執行

    .\.venv\Scripts\python.exe server.py

想讓自己能在視窗一確認下載，改用

    .\.venv\Scripts\python.exe server.py --allow-download

API 權限不變。確認分享者、路徑、大小及下載權限後才輸入 YES。音檔儲存到 downloads，一次一筆，含排隊限 1800 秒。Ctrl+C 會停止伺服器並取消進行中的工作。只核對大小，無法從搜尋資訊驗證真實內容或品質。服務重啟會清空結果。斷線請重新啟動後再搜尋。

## 串接 Agent

有 HTTP 工具匯入功能時，匯入 openapi.json，將 agent.token 的內容填入工具的 Bearer Token 密鑰欄位，並將 AGENT_PROMPT.md 當作操作指引。請勿直接貼金鑰到對話。也可以使用本機受限命令工具執行 agent.py 的 search、results、recommend。支援 --no-wait 立即回傳搜尋 ID。沒有內建 LLM，不需在伺服器設定模型金鑰。AI 判斷由你自己的 Agent 執行。

API 限 127.0.0.1:8787。雲端 Agent 不能直接連到你電腦的 localhost，需有能在本機執行的工具或連接器。請勿將此服務直接公開上網。API 金鑰只授權搜尋與提交建議。若 Agent 擁有完整電腦操作、shell 或檔案權限，這層限制無法隔離它，建議只提供三個 HTTP 工具。account.json 為明文，請勿分享。刪除 agent.token 後重啟可換金鑰。

### PowerShell 直接測試 REST

    $headers = @{ Authorization = "Bearer " + (Get-Content .\agent.token -Raw).Trim() }
    $url = "http://127.0.0.1:8787/searches"
    $body = @{ query="Sample Band Blue Sky"; artist="Sample Band"; title="Blue Sky"; limit=10 } | ConvertTo-Json
    $job = Invoke-RestMethod -Uri $url -Method Post -Headers $headers -ContentType "application/json; charset=utf-8" -Body ([Text.Encoding]::UTF8.GetBytes($body))
    do {
        Start-Sleep -Seconds 3
        $r = Invoke-RestMethod -Uri "$url/$($job.search_id)" -Headers $headers
    } while ($r.status -eq "searching")
    $r.candidates | Format-Table candidate_id,filename,text_score,extra_versions

POST /searches 接受 query、選填 artist、title、limit（1～50）。正式搜尋等待 25 秒，一次一筆。忙碌或 100 筆快取已滿會回 429。GET /searches/{sid} 取得結果及最後一次推薦。POST /searches/{sid}/recommendation 接受 {"candidate_id":"完整編號","reason":"單行理由"}，無符合時 candidate_id 傳 null。每筆搜尋自建立起有效 30 分鐘。回傳的 text_score 是字詞比對分數，並非信心機率。無須依照分數第一名推薦。只有本機視窗能確認，沒有 HTTP 下載路由。

### 測試

    .\.venv\Scripts\python.exe -m unittest -v

測試使用本機 HTTP 與模擬 P2P 連線。slsk_search_py38.py 是沿用的底層模組，也保留舊 CLI，請勿把這個檔案當作 Agent 工具。舊 CLI 的 results.json 編號與 API 無關。
