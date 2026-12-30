# SlskAgent

SlskAgent 是給 MuseAI 等 Agent 使用的本機 Soulseek 搜尋服務。你用自然語言描述想找的音檔，Agent 透過 REST API 搜尋、比較版本並提出建議。**提交有效推薦就會自動下載，請先確認有權取得檔案。**

[推薦清單](#review) · [Swagger UI](#swagger) · [離線試跑](#demo) · [MuseAI 串接方式](#muse) · [REST API](#api) · [正式使用](#live) · [測試與限制](#tests)

## 目前做到了什麼

| 角色 | 已實作的工作 |
| --- | --- |
| Python 服務 | 維持 Soulseek 連線、非同步搜尋公開音檔、去重、初步排序、暫存搜尋結果、持久保存歌單與多個推薦來源 |
| MuseAI 或其他外部 Agent | 建立歌單，依使用者需求比較、補歌及推薦多個來源 |
| 本機使用者 | 在推薦頁查看理由與完整路徑，追蹤進度、取消任務或手動重試，也可沿用主控台 |

服務不含語言模型，不需設定模型金鑰。只啟動伺服器會得到規則排序，語意判斷由你另外接入的 Agent 完成。

## 2.0 升級與補歌

停止服務後，先備份原有的 `review.sqlite3` 與 `review-demo.sqlite3`（若存在），執行 `git pull` 並用原本的 Python 環境重啟。首次開啟會自動移轉舊推薦，每筆成為獨立曲目，同名歌單分組，缺少名稱的歸入「未分類」。未找到的紀錄也保留，舊資料沒有曲名時暫用搜尋字。若需回退至 1.x，請還原備份。請讓 MuseAI 重新匯入新版 `openapi.json`。

可以先請 MuseAI「建立週末歌單，先列出這三首，再逐首找來源，每首最多推薦三個」。之後說「週末歌單的第二首改用日文原名，第三首可接受 Live，只補這兩首」。即使搜尋已過期或服務重啟，Agent 仍可查歌單繼續處理。完整請求見 [歌單與補歌範例](AGENT_PROMPT.md)。

<a id="demo"></a>
## 先跑一次離線示範

以下使用 Windows PowerShell、Git 和 Python 3.8。若已下載 ZIP，解壓縮後進入含有 `server.py` 的目錄，略過前兩行。

```powershell
git clone https://github.com/uni2tw/SlskAgent.git
cd SlskAgent
py -3.8 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe server.py --demo
```

保留第一個視窗。在同一目錄開啟第二個 PowerShell，依序執行下列兩次搜尋。

```powershell
py -3.8 agent.py search "Sample Band Blue Sky" --artist "Sample Band" --title "Blue Sky"
py -3.8 agent.py search "Sample Band Blue Sky Live" --artist "Sample Band" --title "Blue Sky"
```

示範模式固定使用四筆虛構資料，不登入 Soulseek、不建立帳號，也不傳輸音檔。第一次應以未標示其他版本的 FLAC 排第一，第二次應改為 `Sample Band - Blue Sky (Live).mp3`。兩次搜尋各有自己的編號。

將 `SID` 換成第二次回傳的 `search_id`，`CID` 換成該次結果中完整的 `candidate_id`（含前綴）。

```powershell
py -3.8 agent.py results SID
py -3.8 agent.py recommend SID CID "歌手、曲名與指定的 Live 版本相符"
```

第一個視窗會顯示建議。輸入完整候選編號，按 Enter 預覽，再輸入 `YES` 模擬確認或 `NO` 取消。用 Ctrl+C 停止服務。

<a id="review"></a>
## 查看推薦與批次下載

開啟 **`{BASE_URL}/recommendations`**。例如 Nginx 的路徑前綴是 `/slsk`，請開啟 `https://example.org/slsk/recommendations`。本機測試時可在服務啟動網址後加上 `/recommendations`。

1. 使用 `server.py` 啟動。想先試介面可加上 `--demo`，照上方步驟搜尋並送出推薦，模擬模式不會寫入音檔。
2. 首次啟動新版服務會在專案目錄建立 `owner.token`。在頁面貼上這個檔案的內容，無須加 Bearer。可勾選「記住這台裝置 30 天」，重新整理、關閉瀏覽器或服務重啟後仍可登入。未勾選時僅在此頁保留金鑰，重新整理需再次登入。
3. 可選歌單或「只看未找到」。展開「選擇下載來源」切換分享者。舊版單次搜尋顯示最後一筆推薦。只有搜尋、尚未送出推薦時，清單不會顯示該次搜尋。若推薦為空，會顯示理由，無法勾選。已提交的推薦會保留至手動清除。原始搜尋仍在建立 30 分鐘後過期，但推薦頁仍可使用已保存的檔案資訊下載。
4. 如需手動重試，可逐筆勾選或全選，每批最多 50 筆。按「下載所選」，用 ↑ ↓ 調整順序，核對預覽檔名、分享者和完整路徑後按「確認加入佇列」。若推薦已變更或清除，整批不會加入，請重新勾選。請勿重複選取同一分享者的相同檔案。
5. 若同一首歌有其他來源，可以在確認視窗勾選「允許切換至下列備選來源」（預設關閉）。請逐筆核對，備選可能有不同版本、格式、大小和檔名。後續新增的推薦也會加入備選，遇到成功即停止。每次正式嘗試各有 1,800 秒上限，大小警告視為完成。若不同曲目共用了同一來源，請分批處理或關閉備選。
6. 「下載任務」每 3 秒更新排隊狀態、傳輸進度及失敗原因。依序處理，單筆失敗會繼續下一筆。成功下載（或模擬完成）會自動移入「已完成」，不會自動切換頁籤。完成紀錄依完成時間由新到舊顯示，保存於 SQLite。可回推薦結果重試仍在清單內的失敗項目。關閉網頁不影響已確認的工作。已核准的未完成任務會在重啟後自動恢復。
7. 「移除此曲」及「清除所選」會移除整首曲目與所有來源。選定歌單可刪除整份歌單，在全部歌單下「清除所有歌單」會移除所有歌單與曲目，操作前皆需確認。清除不會取消已核准的下載，也不會刪除音檔或下載紀錄。若確認期間清單已改變，請重新核對。

### 推薦與下載

正式模式下，歌單及單次搜尋的有效推薦都會自動排隊。已移除開關及 `POST /review/auto-download`。請只將 Agent 金鑰交給可信任的工具，且只提交有權下載的內容。單純搜尋、讀取歌單或提交空結果不會啟動下載。

- **升級前請檢查推薦清單。** 啟動時會補排有來源但沒有任務的曲目，並替來源失敗的任務補試尚未嘗試的來源。舊版已清除的下載紀錄無法辨識，若仍留著推薦，可能再次下載。請在舊版先移除不想補抓的推薦。
- 自動任務沿用建議曲號與檔名，依速度優先切換來源。排隊或傳輸中收到新來源會增加備選。第二輪仍未收到資料時，速度優先會先嘗試新來源，保留舊來源稍後重試。已收到資料時不打斷傳輸。
- 已完成、取消或需要本機處理的任務不會自動重抓。新版清除任務紀錄時會記住曲目 ID，避免重啟或補來源後重建任務。仍可在推薦頁手動指定來源重試。
- 提交推薦後，`added_sources` 和 `duplicate_sources` 分別代表新加入與重複的來源數。查看 `download_action` 確認實際處理結果。這些數字不代表完成下載。

| download_action | 處理結果 |
|---|---|
| queued / requeued | 新增任務／來源失敗後重新排隊 |
| fallback_added | 已加入目前任務的備選 |
| duplicate / no_source | 重複提交／沒有來源 |
| already_used / limit_reached | 已試過或已有其他任務使用／已達備選上限 |
| completed / cancelled / cleared | 已完成／已取消／已清除紀錄 |
| requires_owner | 需人工處理，請檢查下載任務及伺服器訊息 |

### 重啟與補來源

推薦頁手動確認和自動建立的下載任務保存在 SQLite。服務重啟後，已核准的排隊、傳輸和等待重試任務仍會恢復。沿用曲號、檔名、歌單資料夾及備選策略，略過已失敗的來源。中斷的檔案從頭下載，不接續舊 `.part`。主控台與 CLI 不在恢復範圍內。舊版本未保存的任務無法回復。

失敗、取消與完成紀錄保留到手動清除。重啟不會重試失敗的同一來源。若服務在正式歸檔與寫入完成紀錄之間異常終止，請先核對檔案，程式會暫停自動重試以免重複下載。

用 `getPlaylist` 查詢每首的 `download_status`。原本的 `status=ready` 只表示已有推薦。可比較 `received_bytes` 與 `idle_seconds` 了解進度，排隊和第二輪等待不算失敗。每筆 `recommendations[].download_status` 回報個別來源狀態。

- `needs_new_sources=true` 表示現有來源都失敗了。請 MuseAI 另找同版本的來源，用原曲目 ID 呼叫 `appendRecommendations`。相同分享者及完整路徑即使換了候選 ID 也不會當成新來源。
- `requires_owner=true` 表示歸檔或中斷異常，請查看下載任務。若仍有未嘗試的推薦，可手動選取。
- 授權給 Agent 的工具只提供查詢與推薦。SlskAgent 不會主動喚醒 MuseAI。可請它「檢查週末歌單，只替來源都失敗的曲目補新來源」。

### 遇到排隊時怎麼處理

下載確認視窗預設「速度優先」。三種策略都會先試你選定的來源。Agent 後續提交的新來源也能加入手動任務的備選。建議請 MuseAI 找同版本、不同分享者的 2–3 筆候選。

| 策略 | 何時切換 |
|---|---|
| 速度優先 | 第一輪若對方回報排隊名次，或 15 秒內尚未收到資料，先停止該次嘗試並改試備選。全部都在等時先處理下一首，保留原曲號。 |
| 格式優先 | 先依上述方式試遍所選副檔名的來源，包含第二輪等待。該格式都失敗才試下一種格式。 |
| 推薦順序優先 | 依確認順序等待，每個來源失敗或逾時才試下一個。 |

第一輪收到資料後就不受 15 秒限制。第二輪只重試先前等待中的來源，已回報名次的優先，名次較小的先試。無名次時參考搜尋當時的排隊人數。重新請求可能需要重新排隊。每次嘗試最多 30 分鐘，包含等候及傳輸，第二輪仍然逐首處理。下載紀錄顯示「稍後重試」與各次嘗試的原因。

### 中斷與清除

在「下載任務」按「取消下載」或「全部中斷」，確認後停止選取的工作，包括等候與第二輪重試，不再切換備選。中斷後會嘗試清除本次下載的 .part 暫存檔。取消後可回推薦頁重新勾選。

「清除此紀錄」可移除單筆已結束的紀錄；「下載任務」可批次清除失敗／取消紀錄，「已完成」可批次清除完成紀錄。兩者互不影響，清除後可以重新下載。所有清除紀錄操作都保留音檔、歌單資料夾對應及推薦。這些控制僅限推薦頁擁有者，範圍是網頁送出的工作，不含主控台或獨立 CLI 下載。

**曲目順序**　自動下載及手動確認預設「沿用歌單曲號」。例如第 3 首先完成、第 2 首隔天才補到來源，檔名仍以 `03_`、`02_` 開頭。缺歌會留空號。新增曲目時先保留各自指定的曲號，重複的改配最小空號，未填的預設接在最後。修改曲序撞號時回傳 409。舊版單次搜尋指定歌單也會分配曲號。

同歌單排隊中、已完成和待重試的任務會保留曲號。清掉紀錄後，若歌單資料夾還有 `NN_` 開頭的音檔，沿用曲號時會避開它和其他曲目的預留號。實際檔名請看下載紀錄。程式不會回頭改名或更動音訊標籤。

手動選「本批重新編號」可指定起始曲號（1 至 999），依確認清單連續編號，碰到已占用的下載曲號會提示改號。選「不加曲號」則不加前綴。編號時會移除來源檔名開頭的 1 至 3 位數字及其後的空格、點、底線或連字號，數字開頭的歌名請先確認預覽。主控台仍使用原檔名。

**檔名確認**　「使用 AI 建議檔名」與曲號模式可獨立切換。可在確認視窗直接修改每首的檔名主體，手動修改優先，清空則沿用來源名稱。這些修改只套用到當次下載，不會改寫推薦。

### 依歌單名稱歸檔

- Agent 透過 `POST /playlists` 提供的 `name` 直接作為資料夾名稱。例如 `downloads/週末歌單/01_歌名.flac`。手動確認及自動下載、備選來源都採用相同的規則。
- 首次核准下載時將 `playlist_id` 與合法化後的實際資料夾名稱保存在 SQLite。後續補歌、歌單改名及重啟都沿用該資料夾；不會自動搬移既有音檔。刪除歌單／清除完成紀錄也不會刪除資料夾或對應資料。
- Windows 禁用字元更換為底線，保留裝置名加底線，限制資料夾名稱長度；清理後同名（含大小寫）或未被本服務記錄的既有資料夾會附加歌單 ID，避免混用。若 Windows 7 的完整路徑過長，請縮短專案路徑或歌單／歌曲名稱。
- 沒有歌單的舊版單次搜尋（未分類）及直接主控台／CLI 下載仍放在 `downloads/`。既有下載檔案不會自動搬移，也不會匯入歷史紀錄。
- 只在傳輸及大小驗證成功後才建立子資料夾並發布正式檔案。若歸檔失敗，保留已驗證的 `.part` 檔案供檢查，並標記任務失敗，不再嘗試其他來源。完成頁顯示實際相對路徑及完成時間。

### 下載中的 .part 檔案

手動、自動、主控台及 CLI 下載都先寫入 downloads/ 根目錄的暫存檔，例如 `01_Song.flac.part`。傳輸完成且檔案關閉後，確認本機大小大於零，並與傳輸宣告及接收位元組數一致，才發布為正式檔案 `01_Song.flac`（歌單下載發布至歌單子資料夾）。只有搜尋結果的大小不同時，仍會完成並顯示警告。監看下載目錄的程式可以略過所有 `.part` 檔案。

- 取消、逾時、傳輸失敗或切換備選時，會嘗試移除本次暫存檔。大小驗證失敗或無法更名時會保留暫存檔供檢查。
- 遇到舊暫存檔會另取名稱，不會接續寫入。若正式檔名已存在，會改用 `01_Song (1).flac` 等名稱，保留原檔。
- 異常關機或檔案遭占用可能留下 `.part`。確認沒有下載工作後再手動處理。Windows 使用不覆寫的更名，Linux 等系統使用硬連結避免覆寫，下載根目錄與歌單子資料夾須位於同一檔案系統並支援該操作。

**音檔存放於伺服器的 `downloads/` 目錄**，與 `server.py` 同層。瀏覽器負責管理下載，不會把音檔另存到手機或電腦的瀏覽器下載目錄。

| 角色 | 金鑰 | 可用操作 |
| --- | --- | --- |
| MuseAI、Swagger UI | `agent.token` | 搜尋、查詢、提交推薦並觸發下載 |
| 推薦頁 | `owner.token` | 查看推薦與下載紀錄、確認下載 |

管理頁的 `/review/` 路由使用獨立金鑰或登入憑證，不列入 Agent 的 OpenAPI。不要把 `owner.token` 提供給 Agent。透過 Nginx 使用請啟用 HTTPS，將 `/recommendations` 和 `/review/` 一起代理，保留 Authorization、Cookie、Set-Cookie 及 X-Slsk-Review 標頭。

### 保存位置與登入管理

- 正式模式使用專案目錄的 `review.sqlite3`，示範模式使用獨立的 `review-demo.sqlite3`。服務帳號需有寫入權限。這些資料庫包含搜尋字、分享者、路徑與推薦理由，請勿公開或提交。舊版只存於記憶體的推薦無法自動轉入，第一次更新前請先處理需要的項目。
- 保存的分享者可能離線或移動檔案，下載失敗時可重新搜尋。清單只保存推薦項目，不會保存整份搜尋結果。
- 記住裝置使用有效期 30 天的 HttpOnly、SameSite=Strict Cookie。伺服器只儲存登入憑證摘要。用 HTTPS 開啟頁面會設定 Secure。請只在私人裝置勾選。按「登出」可撤銷該次登入。若遺失裝置，停止服務，換掉 `owner.token` 後重新啟動即可使原登入憑證失效。Swagger UI 仍需另外授權。

<a id="swagger"></a>
## 用 Swagger UI 測試 API

已有舊版環境時，先重新執行 `.\.venv\Scripts\python.exe -m pip install -r requirements.txt`，再重啟服務。可以先用 `server.py --demo`，不需要 Soulseek 帳號。

1. 用瀏覽器開啟 `{BASE_URL}/docs`。若 Nginx 掛在 `/slsk/`，例如 `https://example.org/slsk/docs`。本機直連可在啟動時顯示的服務網址後加上 `/docs`。
2. 按 **Authorize**，在 **bearerAuth** 的 Value 貼上 `agent.token` 檔案中的值。**只貼 Token 本身**，Swagger UI 會自動加上 `Bearer `。按 **Authorize** 再按 **Close**。
3. 展開 **POST /searches**，按 **Try it out**。保留預填的示範 JSON，按 **Execute**。從 202 的 Response body 複製 `search_id`，不含引號。
4. 展開 **GET /searches/{sid}**，按 **Try it out**，將剛才的編號貼入 `sid` 後按 **Execute**。若仍是 `searching`，稍後再按 **Execute**。示範模式完成後可看到四筆候選。
5. 選用 **POST /searches/{sid}/recommendation**。沿用同一個 `sid`，將範例中的 `REPLACE_WITH_CANDIDATE_ID` 換成該次搜尋的完整候選編號，修改理由並執行。再查一次 GET 即可看到 `recommendation`。正式模式下測試推薦也會觸發下載。

`/docs`、其靜態資源與 `/openapi.json` 可匿名讀取。所有業務 API 都需要 Token。文件資源由本機套件提供，無須連到 CDN。重新整理後需重新授權。請勿分享含 Authorization 標頭的畫面或 curl 範例。若文件僅限私人使用，請在 Nginx 一併限制整個服務路徑的存取。

<a id="muse"></a>
## MuseAI 串接方式

工具需要兩項設定，實際值由部署者提供。

| 設定 | 用途 |
| --- | --- |
| `BASE_URL` | API 對外基底網址，包含 Nginx 的路徑前綴，結尾不加斜線 |
| Bearer Token | 伺服器首次啟動建立的 `agent.token` 內容，填入工具的密鑰欄位 |

若 Nginx 對外提供 `https://example.org/slsk`，建立搜尋的完整網址就是 `https://example.org/slsk/searches`。Nginx 轉送給 Python 時需移除 `/slsk` 前綴，保留 `Authorization` 標頭。實際部署可改用其他網域或路徑。

- **OpenAPI** — 匯入線上規格 `{BASE_URL}/openapi.json` 或 [openapi.json](openapi.json)，將工具的伺服器網址設成實際的 `BASE_URL`。規格使用相對網址 `./`。若從 GitHub 或本機檔案匯入，請先覆寫伺服器網址再設定金鑰。若工具不支援覆寫，請先修改匯入副本的 `servers[0].url`。
- **HTTP** — 將下表路徑直接接在 `{BASE_URL}` 後。可參閱 [呼叫範例](AGENT_PROMPT.md)。
- **本機 CLI** — [agent.py](agent.py) 直接連同一台電腦上的預設服務並讀取本機金鑰。透過 Nginx 串接時請使用 HTTP 或 OpenAPI。

工具提供搜尋、查詢、歌單管理與推薦操作。搜尋策略、偏好格式及推薦筆數由呼叫端依需求決定。

<a id="api"></a>
## REST API

每次請求都需 `Authorization: Bearer <token>`，POST、PATCH、PUT 使用 `Content-Type: application/json`。

| 工具 | HTTP 路徑 | 回傳 |
| --- | --- | --- |
| `searchAudio` | `POST /searches` | 202 和 `search_id` |
| `getCandidates` | `GET /searches/{sid}` | 狀態、完成後的 `total`、`candidates` 與已提交的最後一筆 `recommendation` |
| `recommendAudio` | `POST /searches/{sid}/recommendation` | 記錄推薦並回傳下載處理結果 |
| `listPlaylists` | `GET /playlists` | 歌單 ID、名稱、總首數與缺歌數 |
| `createPlaylist` | `POST /playlists` | 建立歌單，回傳曲目 ID |
| `getPlaylist` | `GET /playlists/{id}` | 歌單內容及各曲來源 |
| `renamePlaylist` | `PATCH /playlists/{id}` | 修改名稱 |
| `addTracks` | `POST /playlists/{id}/tracks` | 追加並回傳新曲目 |
| `updateTrack` | `PATCH /tracks/{id}` | 修改曲名、歌手、順序或建議檔名 |
| `appendRecommendations` | `POST /tracks/{id}/recommendations` | 追加來源，可重複提交 |
| `replaceRecommendations` | `PUT /tracks/{id}/recommendations` | 以完整陣列替換，傳空陣列可清空來源並保留曲目 |

歌單名稱不可重複。建立與新增每次 1–200 首。每首最多 20 個來源，可來自多次搜尋，依分享者與完整路徑去重，優先序數字小者優先。新增來源需尚未過期的候選 ID，本曲已保存的來源可在搜尋過期後繼續沿用。曲目編輯、追加和替換都可帶 `revision` 以檢查是否已被修改。舊版 `recommendAudio` 仍會取代同次搜尋的推薦，歌單操作請使用新端點。

本機命令列也支援 `agent.py list`、`get ID`、`create JSON`、`rename ID JSON`、`add ID JSON`、`edit ID JSON`、`append ID JSON`、`replace ID JSON`。JSON 參數可用 `-` 從標準輸入讀取 UTF-8。

建立搜尋時，只有 `query` 送往 Soulseek。`artist` 與 `title` 用於本機排序。

```json
{
  "query": "Sample Band Blue Sky Live",
  "artist": "Sample Band",
  "title": "Blue Sky",
  "limit": 10
}
```

`query` 必填，最多 180 字。`artist`、`title` 各最多 120 字。`limit` 預設 10，範圍 1 至 50。`total` 是截取前的候選數。格式偏好由 Agent 比較，API 沒有 `extensions` 參數。

收到 202 後，將回傳的 `search_id` 代入 `{sid}` 查詢。`searching` 表示仍在收集結果，`done` 表示已完成，`failed` 時可查看 `error`。

提交推薦時，使用同次搜尋回傳的完整編號。若沒有適合的候選，`candidate_id` 可傳 JSON `null`。

```json
{
  "candidate_id": "7c7a9685b687-1",
  "reason": "檔名包含指定的 Live，歌手與曲名也相符。雖然是 MP3，仍比未標示現場版的 FLAC 更符合需求。",
  "playlist": "週末歌單",
  "suggested_order": 2,
  "suggested_filename": "Blue Sky (Live) - Sample Band"
}
```

`reason` 必填，單行最多 500 字。再次提交會取代該次搜尋先前的建議。

### 讓 MuseAI 統一檔名與曲序

更新服務後，若工具使用匯入的規格副本，請重新匯入 `{BASE_URL}/openapi.json` 或重新同步工具。可直接要求 MuseAI「把這幾首歌依清單順序加入週末歌單，檔名統一為 {{title}} - {{artists}}」。Agent 應送出已填好的文字，伺服器不會解讀模板。詳見 [AGENT_PROMPT.md](AGENT_PROMPT.md)。

| 選填欄位 | 填法 |
|---|---|
| `playlist` | 同一批填相同名稱，單行 1–100 字 |
| `suggested_order` | 歌單內的排序，整數 1–9999 |
| `suggested_filename` | 曲名 - 歌手，保留版本。單行 1–120 字，UTF-8 最多 230 bytes，不含曲號、副檔名與路徑。無法確認就省略 |

建議檔名中的 Windows 禁用符號會換成底線，保留裝置名會加底線，音訊副檔名依來源檔案決定。上述範例若排在第二首，可存成 `02_Blue Sky (Live) - Sample Band.mp3`。原有只送候選編號與理由的呼叫仍可用。

```powershell
py -3.8 agent.py recommend SID CID "版本相符" --playlist "週末歌單" --suggested-order 2 --suggested-filename "Blue Sky (Live) - Sample Band"
```

### 如何判讀排序

`text_score` 是 0 到 100 的文字比對分數。程式會正規化大小寫與全半形，去掉常見曲目編號，比對檔名及最多三層上層資料夾。分數越高代表文字越接近，無法表示音訊正確的機率。

| 欄位 | 判讀方式 |
| --- | --- |
| `artist_match` | 指定歌手是否出現在檔名或資料夾中。未指定時為 `null` |
| `terms_in_filename`、`terms_not_found` | 檔名中符合的詞，以及連資料夾都沒找到的詞 |
| `extra_versions`、`missing_versions` | 多出或缺少的版本標記，例如 Live、Remix、Cover、伴奏 |
| `free_slots`、`queue_size`、`speed_Bps` | 同分時依序優先選有空位、排隊較少、回報速度較高的來源 |

<details>
<summary>用 PowerShell 直接呼叫 REST API（在存有 agent.token 的目錄執行）</summary>

```powershell
$headers = @{ Authorization = "Bearer " + (Get-Content .\agent.token -Raw).Trim() }
$baseUrl = (Read-Host "API Base URL").TrimEnd("/")
$url = "$baseUrl/searches"
$body = @{ query="Sample Band Blue Sky"; artist="Sample Band"; title="Blue Sky"; limit=10 } | ConvertTo-Json
$job = Invoke-RestMethod -Uri $url -Method Post -Headers $headers -ContentType "application/json; charset=utf-8" -Body ([Text.Encoding]::UTF8.GetBytes($body))
for ($i = 0; $i -lt 15; $i++) {
    Start-Sleep -Seconds 3
    $r = Invoke-RestMethod -Uri "$url/$($job.search_id)" -Headers $headers
    if ($r.status -ne "searching") { break }
}
$r | Select-Object search_id,status,total,error
$r.candidates | Format-Table candidate_id,filename,text_score,extra_versions
```

</details>

<a id="live"></a>
## 正式使用

先停止示範服務。第一次正式啟動會產生 `account.json` 並嘗試登入。要沿用帳號，請在啟動前將自己的 `account.json` 放在專案目錄，包含 `username` 和 `password` 兩個欄位。避免同一帳號同時登入其他客戶端。

~~~powershell
.\.venv\Scripts\python.exe server.py
~~~

正式模式收到有效推薦會自動下載。若在互動式終端執行，也可在伺服器視窗輸入候選編號，核對路徑、分享者、大小和下載權限後輸入 `YES`。檔案寫入 `downloads/`，一次一個，含排隊最多 1,800 秒。完成時核對檔案大小。

若顯示「下載完成，大小與搜尋紀錄不同」，代表傳輸完成，傳輸宣告、已接收與本機檔案的位元組數相符，但與搜尋時的數字不同。下載紀錄會列出四個數值。若檔案為空、缺少傳輸大小或傳輸與本機大小不符，仍會標示失敗。大小相符不保證音訊內容正確。已安裝 FLAC 命令列工具時，可使用 `flac -t "檔案路徑.flac"` 檢查音訊串流。

**保護本機資料** — `account.json` 內含明文密碼。不要分享或提交該檔、`agent.token`、`owner.token` 或下載內容。要更換 API 金鑰，停止服務、移除 `agent.token` 後重新啟動並更新工具設定。請勿將服務直接公開上網。若 Agent 有完整 Shell 或桌面控制權，仍可繞過這些工具的權限範圍。

<a id="tests"></a>
## 測試與限制

```powershell
.\.venv\Scripts\python.exe -m unittest -v
```

已在 Linux、CPython 3.8.20 通過全部 77 項離線測試。[路徑測試](test_download_paths.py) 涵蓋歌單資料夾命名及衝突處理。[歌單測試](test_playlists.py) 涵蓋舊資料移轉、跨次補歌、替換、過期、備選確認與自動下載。[推薦頁測試](test_review.py) 涵蓋權限隔離、批次確認、重啟保存、清除、登入撤銷、拒絕變更或重複項目、失敗重試與離線模擬。[API 測試](test_api.py) 涵蓋驗證、版本排序、空結果、編號歸屬、過期與人工確認。[底層測試](test_slsk.py) 涵蓋搜尋、選檔、下載開關、完成、失敗和逾時。測試模擬 P2P 連線，尚未驗證 Windows 7 搭配 Python 3.8.9、實際 Soulseek 傳輸或 MuseAI 端到端串接。

| 情況 | 處理方式 |
| --- | --- |
| HTTP 401 | 檢查工具使用的 Bearer Token 是否與本機一致 |
| HTTP 400 或 415 | 檢查 JSON 欄位、候選編號是否屬於該次搜尋，以及 Content-Type |
| HTTP 429 | 同時只能執行一筆搜尋。正式搜尋收集結果 25 秒，最多保留 100 筆任務。等待目前搜尋完成或舊任務過期 |
| HTTP 404 或編號失效 | 原始搜尋只存在記憶體，自建立起有效 30 分鐘。重啟或過期後須重新搜尋，已提交推薦仍可從推薦頁操作 |
| 連線中斷 | 重新啟動服務再搜尋，目前沒有自動重連 |

底層 [slsk_search_py38.py](slsk_search_py38.py) 保留獨立 CLI。其 `results.json` 編號與 API 的 `candidate_id` 不通用。Agent 請使用 [agent.py](agent.py) 或 HTTP 工具。
