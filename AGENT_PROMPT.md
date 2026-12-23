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

{
  "candidate_id": "{candidate_id}",
  "reason": "歌手與曲名相符",
  "playlist": "週末歌單",
  "suggested_order": 1,
  "suggested_filename": "Blue Sky - Sample Band"
}
```

`candidate_id` 使用同次搜尋中某筆候選的完整編號，或傳 `null` 表示沒有合適的結果。`reason` 為必填單行文字，最多 500 字。再次呼叫會覆蓋上次推薦。此操作不會下載檔案。

多首歌曲請逐首搜尋並提交，三個新增欄位均可省略。

- `playlist` 同一批使用同一名稱，最多 100 字。
- `suggested_order` 依使用者清單順序，未指定時依建議播放順序，從 1 開始，最大 9999。請勿依搜尋完成時間編號。
- `suggested_filename` 依指定格式填入實際文字，例如 `{{title}} - {{artists}}` 填成 `Blue Sky - Sample Band`。預設「曲名 - 歌手」，保留 Live 等版本。省略路徑、曲號及副檔名，最多 120 字且不超過 230 UTF-8 bytes。資訊不確定或無合適候選時省略檔名。
