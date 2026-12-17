"""LINE / Telegram 綁定用 webhook。啟動: uvicorn bot_webhook:app --host 0.0.0.0 --port 8080"""
import base64, hashlib, hmac, os
import psycopg, requests
from fastapi import FastAPI, Header, HTTPException, Request
app = FastAPI()
DB = os.environ["DATABASE_URL"]
TG_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TG_SECRET = os.environ["TELEGRAM_WEBHOOK_SECRET"]
LINE_TOKEN = os.environ["LINE_CHANNEL_ACCESS_TOKEN"]
LINE_SECRET = os.environ["LINE_CHANNEL_SECRET"]
HELP = "請到網站「通知設定」產生綁定碼,再把 8 碼綁定碼貼給我。輸入「停止」可關閉通知。"
def link(code, channel, address, extra=None):
    with psycopg.connect(DB) as conn, conn.cursor() as cur:
        cur.execute("""delete from link_code where code=%s and channel=%s and expires_at>now()
                       returning user_id""", (code.strip().upper(), channel))
        row = cur.fetchone()
        if not row:
            return False
        cur.execute("""insert into notification_channel (user_id, channel, address, extra)
                       values (%s,%s,%s,%s)
                       on conflict (user_id, channel, address) do update set enabled = true""",
                    (row[0], channel, address, extra))
        return True
def disable(channel, address):
    with psycopg.connect(DB) as conn, conn.cursor() as cur:
        cur.execute("update notification_channel set enabled=false where channel=%s and address=%s",
                    (channel, address))
def tg_reply(chat_id, text):
    requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                  json={"chat_id": chat_id, "text": text}, timeout=15)
def line_reply(reply_token, text):
    requests.post("https://api.line.me/v2/bot/message/reply",
                  headers={"Authorization": f"Bearer {LINE_TOKEN}"},
                  json={"replyToken": reply_token, "messages": [{"type": "text", "text": text}]}, timeout=15)
def handle_text(channel, address, text, reply):
    t = text.strip()
    if t.lower() in ("/stop", "停止"):
        disable(channel, address)
        return reply("已關閉通知。")
    code = t.split()[-1] if t.startswith("/start") and len(t.split()) > 1 else t
    if len(code) == 8 and link(code, channel, address):
        return reply("綁定成功!之後追蹤的計畫有更新,我會通知你。")
    reply(HELP)
@app.get("/healthz")
def healthz():
    return {"ok": True}
@app.post("/telegram")
async def telegram(req: Request, x_telegram_bot_api_secret_token: str = Header(None)):
    if not hmac.compare_digest(x_telegram_bot_api_secret_token or "", TG_SECRET):
        raise HTTPException(403)
    msg = (await req.json()).get("message") or {}
    chat = msg.get("chat", {})
    if chat.get("type") == "private" and msg.get("text"):
        cid = str(chat["id"])
        handle_text("telegram", cid, msg["text"], lambda m: tg_reply(cid, m))
    return {"ok": True}
@app.post("/line")
async def line(req: Request, x_line_signature: str = Header(None)):
    body = await req.body()
    sig = base64.b64encode(hmac.new(LINE_SECRET.encode(), body, hashlib.sha256).digest()).decode()
    if not hmac.compare_digest(sig, x_line_signature or ""):
        raise HTTPException(403)
    for ev in (await req.json()).get("events", []):
        uid = ev.get("source", {}).get("userId")
        if not uid:
            continue
        if ev["type"] == "follow":
            line_reply(ev["replyToken"], "歡迎使用區段徵收追蹤。" + HELP)
        elif ev["type"] == "unfollow":
            disable("line", uid)
        elif ev["type"] == "message" and ev["message"].get("type") == "text":
            handle_text("line", uid, ev["message"]["text"], lambda m, t=ev["replyToken"]: line_reply(t, m))
    return {"ok": True}
