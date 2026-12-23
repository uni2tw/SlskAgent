# SlskAgent API 呼叫範例

[完整欄位與限制](README.md#api) · [OpenAPI](openapi.json)

`{BASE_URL}` 由部署者提供，包含反向代理的路徑前綴。以下所有請求都使用工具設定的 Bearer Token。範例中的佔位符須換成實際值。

## 1. 建立搜尋 · searchAudio

```http
POST {BASE_URL}/searches
Authorization: Bearer {TOKEN}
Content-Type: application/json

{"query":"Sample Band Blue Sky","artist":"Sample Band","title":"Blue Sky","limit":10}
```

HTTP 202 回傳 `search_id` 和初始狀態。只有 `query` 必填。

## 2. 查詢結果 · getCandidates

```http
GET {BASE_URL}/searches/{search_id}
Authorization: Bearer {TOKEN}
```

| status | 說明 |
| --- | --- |
| `searching` | 沿用同一個 ID 稍後再查，例如每 3 秒查一次 |
| `done` | `candidates` 為候選陣列，可能為空。`total` 是套用筆數限制前的總數 |
| `failed` | `error` 提供錯誤類型 |

## 3. 記錄推薦 · recommendAudio（選用）

```http
POST {BASE_URL}/searches/{search_id}/recommendation
Authorization: Bearer {TOKEN}
Content-Type: application/json

{"candidate_id":"{candidate_id}","reason":"歌手與曲名相符"}
```

`candidate_id` 使用同次搜尋中某筆候選的完整編號，或傳 `null` 表示沒有合適的結果。`reason` 為必填單行文字，最多 500 字。再次呼叫會覆蓋上次推薦。此操作不會下載檔案。
