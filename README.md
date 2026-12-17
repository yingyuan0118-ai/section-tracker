# 區段徵收追蹤器

追蹤台灣辦理中與預計辦理的區段徵收案:地圖與搜尋、流程階段、農地實價登錄統計(中位數、平均、眾數)、計畫書連結,每日自動更新並透過 Telegram / LINE 通知。

## 目錄

| 路徑 | 內容 |
|---|---|
| `db/schema.sql` | 完整資料庫結構(PostgreSQL + PostGIS,Supabase 適用)、權限、統計函式 |
| `db/seed.sql` | 範例資料 |
| `web/` | 前端靜態網站(Leaflet 地圖 + Chart.js),部署到任何靜態主機 |
| `scripts/run_pipeline.py` | 每日調度器 |
| `scripts/import_lvr.py` | 實價登錄匯入 |
| `scripts/crawl_progress.py` | 各縣市公告進度爬蟲 |
| `scripts/discover_projects.py` | 自動發現新案(進待審核名單) |
| `scripts/monitor_committee.py` | 內政部審議會議預告/紀錄監控 |
| `scripts/send_notifications.py` | LINE / Telegram 推播 |
| `scripts/bot_webhook.py` | Bot 綁定用 webhook(需公開 HTTPS 主機) |
| `.github/workflows/` | 每日排程與心跳檢查 |

## 上線步驟

1. **建立 Supabase 專案**。SQL Editor 依序執行 `db/schema.sql`、`db/seed.sql`。Authentication 的 Email 登入保持開啟,並把網站網址加入 Redirect URLs。
2. **前端**:編輯 `web/config.js`,填入 Project URL、anon key、Bot 名稱。把 `web/` 部署到 GitHub Pages、Netlify 或 Cloudflare Pages。
3. **GitHub Secrets**(Settings → Secrets and variables → Actions):
   - `DATABASE_URL`(Supabase 的 direct connection 或 session pooler 字串,不要用 transaction pooler)
   - `TELEGRAM_BOT_TOKEN`、`LINE_CHANNEL_ACCESS_TOKEN`、`ADMIN_TELEGRAM_CHAT_ID`
   - 可選 Variable:`AUTO_CREATE=1`(自動建立新案,建議先不要開)
4. **Bot webhook**:用 `Dockerfile` 部署到 Cloud Run / Fly.io / Render,環境變數需有 `DATABASE_URL`、`TELEGRAM_BOT_TOKEN`、`TELEGRAM_WEBHOOK_SECRET`、`LINE_CHANNEL_ACCESS_TOKEN`、`LINE_CHANNEL_SECRET`。
   - Telegram:`curl "https://api.telegram.org/bot<TOKEN>/setWebhook" -d "url=https://你的網域/telegram" -d "secret_token=<SECRET>"`
   - LINE:在 LINE Developers Console 設定 Webhook URL 為 `https://你的網域/line` 並啟用。
5. **建立你要追蹤的計畫**(`project` 表),填 `centroid`(地圖點位)、`project_section`(涵蓋的地段,用來配對實價登錄)、`project_document`(計畫書連結)。
6. 在 GitHub Actions 手動執行 `daily-pipeline` 一次確認成功,之後每天台灣 00:05 自動執行。

## 第一次要手動調整的地方

- `scripts/crawl_progress.py` 的 `SOURCES`:`project_name` 要與資料庫計畫名稱一致,`item_selector` 需依各網站實際 HTML 調整。
- `scripts/monitor_committee.py` 的 `MEETING_SOURCES`:加入會議紀錄的 JSON 端點或清單頁(用瀏覽器 Network 分頁找)。
- `scripts/discover_projects.py` 的 `DISCOVERY_SOURCES`:目前只有臺北市;其他縣市與內政部土地開發資訊系統需補端點與欄位對照。
- 實價登錄中文欄名依官方格式撰寫,第一次執行請核對。
- 前端地圖目前以計畫點位呈現,尚未加入縣市邊界選取圖層。

## 審核新案

```sql
select c.id, c.name, c.status_text, p.name as maybe_duplicate, round(c.similarity::numeric,2) sim
from project_candidate c left join project p on p.id = c.suggested_project_id
where c.state = 'pending' order by c.first_seen desc;

select approve_candidate(12, 4::smallint);          -- 確認為新案
select merge_candidate(13, '<project-uuid>');       -- 合併為既有計畫的別名
update project_candidate set state='rejected' where id = 14;
```
