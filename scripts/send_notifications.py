"""把 notification_queue 的待發通知推到 LINE / Telegram,同一使用者同一管道合併成一則。"""
import html, os, time
from collections import defaultdict
import psycopg, requests
from psycopg.rows import dict_row
TG_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
LINE_TOKEN = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "")
MAX_ATTEMPTS = 5
ICON = {"stage_change": "📍", "new_document": "📄", "committee_notice": "📅",
        "committee_result": "🏛️", "new_project": "🆕", "price_alert": "💰", "other": "ℹ️"}
line_quota_hit = False
def build_text(rows, html_mode):
    lines = [f"📢 區段徵收追蹤:{len(rows)} 則更新"]
    for r in rows:
        icon = ICON.get(r["type"], "•")
        title = html.escape(r["title"]) if html_mode else r["title"]
        lines.append(f"\n{icon} {title}")
        if r["url"]:
            lines.append(f'<a href="{html.escape(r["url"])}">查看來源</a>' if html_mode else r["url"])
    return "\n".join(lines)
def send_telegram(chat_id, rows):
    text = build_text(rows, True)[:4096]
    for _ in range(2):
        r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                          json={"chat_id": chat_id, "text": text, "parse_mode": "HTML",
                                "disable_web_page_preview": True}, timeout=20)
        if r.status_code == 429:
            time.sleep(min(r.json().get("parameters", {}).get("retry_after", 5), 30))
            continue
        if r.status_code in (400, 403):
            return "dead"
        r.raise_for_status()
        return "ok"
    return "retry"
def send_line(user_id, rows):
    global line_quota_hit
    text = build_text(rows, False)
    chunks = [text[i:i + 4900] for i in range(0, len(text), 4900)][:5]
    r = requests.post("https://api.line.me/v2/bot/message/push",
                      headers={"Authorization": f"Bearer {LINE_TOKEN}"},
                      json={"to": user_id, "messages": [{"type": "text", "text": c} for c in chunks]}, timeout=20)
    if r.status_code == 429:
        line_quota_hit = True
        return "retry"
    if r.status_code in (400, 403):
        return "dead"
    r.raise_for_status()
    return "ok"
SENDERS = {"telegram": send_telegram, "line": send_line}
CLAIM = """
select q.id, q.user_id, q.channel, q.attempts, e.type, e.title, e.source_url as url
from notification_queue q join change_event e on e.id = q.event_id
where q.status = 'pending' and q.channel in ('line','telegram') and q.attempts < %s
order by q.user_id, q.channel, e.created_at limit 1000
"""
def main():
    with psycopg.connect(os.environ["DATABASE_URL"], row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(CLAIM, (MAX_ATTEMPTS,))
            groups = defaultdict(list)
            for r in cur.fetchall():
                groups[(r["user_id"], r["channel"])].append(r)
        sent = failed = 0
        for (uid, channel), rows in groups.items():
            if channel == "line" and line_quota_hit:
                continue
            ids = [r["id"] for r in rows]
            with conn.cursor() as cur:
                cur.execute("select address from notification_channel where user_id=%s and channel=%s and enabled",
                            (uid, channel))
                addrs = [a["address"] for a in cur.fetchall()]
                if not addrs:
                    cur.execute("update notification_queue set status='failed' where id = any(%s)", (ids,))
                    conn.commit(); failed += len(ids); continue
                results = []
                for a in addrs:
                    try:
                        res = SENDERS[channel](a, rows)
                    except Exception as e:
                        print(f"[ERR] {channel} {a}: {e}"); res = "retry"
                    if res == "dead":
                        cur.execute("update notification_channel set enabled=false where user_id=%s and channel=%s and address=%s",
                                    (uid, channel, a))
                    results.append(res)
                    time.sleep(1.05 if channel == "telegram" else 0.05)
                if "ok" in results:
                    cur.execute("update notification_queue set status='sent', sent_at=now() where id = any(%s)", (ids,))
                    sent += len(ids)
                elif all(x == "dead" for x in results):
                    cur.execute("update notification_queue set status='failed' where id = any(%s)", (ids,))
                    failed += len(ids)
                else:
                    cur.execute("update notification_queue set attempts = attempts + 1 where id = any(%s)", (ids,))
            conn.commit()
        print(f"已發送 {sent} 則,失敗 {failed} 則,LINE 額度/頻率受限: {line_quota_hit}")
if __name__ == "__main__":
    main()
