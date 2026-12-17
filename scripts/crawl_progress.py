"""每日抓取區段徵收進度,寫入資料庫。環境變數: DATABASE_URL"""
import hashlib, json, os, re, time
from datetime import date
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser
import psycopg
import requests
from bs4 import BeautifulSoup
UA = "SectionExpropriationTracker/0.1 (contact: you@example.com)"
DELAY = 2.0
SOURCES = [
    {"name": "桃園 中壢運動公園 最新消息", "project_name": "中壢運動公園區段徵收",
     "type": "html_list", "url": "http://www.zlsp.com.tw/page/news/index.aspx",
     "item_selector": "a", "max_items": 50},
    {"name": "桃園 A20 專案頁", "project_name": "機場捷運A20站地區區段徵收",
     "type": "html_page", "url": "https://land.tycg.gov.tw/cp.aspx?n=4069"},
]
STAGE_RULES = [
    (10, ["點交", "完成區段徵收", "結案"]),
    (9,  ["抵價地分配", "土地分配", "分配結果", "選配"]),
    (8,  ["工程動工", "開工", "施工", "工程完工"]),
    (7,  ["補償費", "發放", "地價補償"]),
    (6,  ["公告區段徵收", "核准區段徵收", "徵收公告", "核准徵收"]),
    (5,  ["土地徵收審議", "徵收計畫書", "報請核准", "審議通過"]),
    (4,  ["公聽會", "協議價購"]),
    (3,  ["核定開發範圍", "抵價地比例", "開發範圍"]),
    (2,  ["可行性評估"]),
    (1,  ["都市計畫", "計畫變更", "細部計畫", "主要計畫"]),
]
DOC_RULES = [
    ("main_plan", ["主要計畫"]), ("detailed_plan", ["細部計畫"]),
    ("public_hearing", ["公聽會"]), ("approval", ["核准", "核定", "審議通過"]),
    ("announcement", ["公告", "通知"]),
]
def classify_stage(text):
    for stage_id, kws in STAGE_RULES:
        if any(k in text for k in kws):
            return stage_id
    return None
def classify_doc(text):
    for dt, kws in DOC_RULES:
        if any(k in text for k in kws):
            return dt
    return "other"
DATE_RE = re.compile(r"(\d{2,4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})")
def parse_date(text):
    m = DATE_RE.search(text or "")
    if not m:
        return None
    y, mo, d = (int(x) for x in m.groups())
    y = y + 1911 if y < 1911 else y
    try:
        return date(y, mo, d)
    except ValueError:
        return None
_robots = {}
session = requests.Session()
session.headers["User-Agent"] = UA
def allowed(url):
    p = urlparse(url)
    base = f"{p.scheme}://{p.netloc}"
    if base not in _robots:
        rp = RobotFileParser(base + "/robots.txt")
        try:
            rp.read()
        except Exception:
            rp = None
        _robots[base] = rp
    rp = _robots[base]
    return True if rp is None else rp.can_fetch(UA, url)
def fetch(url, retries=3):
    if not allowed(url):
        raise PermissionError(f"robots.txt 不允許: {url}")
    for i in range(retries):
        try:
            r = session.get(url, timeout=30)
            r.raise_for_status()
            if not r.encoding or r.encoding.lower() == "iso-8859-1":
                r.encoding = r.apparent_encoding
            time.sleep(DELAY)
            return r
        except requests.RequestException:
            if i == retries - 1:
                raise
            time.sleep(2 ** i)
def extract_items(src, resp):
    items = []
    if src["type"] == "html_list":
        soup = BeautifulSoup(resp.text, "lxml")
        for a in soup.select(src.get("item_selector", "a"))[: src.get("max_items", 50)]:
            title = a.get_text(" ", strip=True)
            href = a.get("href")
            if not title or not href or href.startswith(("#", "javascript")):
                continue
            d = parse_date(title) or parse_date(a.parent.get_text(" ", strip=True))
            items.append({"title": title, "url": urljoin(src["url"], href), "date": d})
    elif src["type"] == "json_api":
        data = resp.json()
        for key in src.get("items_path", "").split("."):
            if key:
                data = data[key]
        f = src["fields"]
        for row in data:
            items.append({"title": str(row.get(f["title"], "")),
                          "url": urljoin(src["url"], str(row.get(f["url"], src["url"]))),
                          "date": parse_date(str(row.get(f["date"], "")))})
    return items
def page_text_events(resp):
    soup = BeautifulSoup(resp.text, "lxml")
    for t in soup(["script", "style", "nav", "footer"]):
        t.decompose()
    lines = [re.sub(r"\s+", " ", l).strip() for l in soup.get_text("\n").split("\n")]
    return [l for l in lines if l and parse_date(l) and len(l) < 200]
def content_hash(resp, src):
    if src["type"] == "json_api":
        body = json.dumps(resp.json(), sort_keys=True, ensure_ascii=False)
    else:
        soup = BeautifulSoup(resp.text, "lxml")
        for t in soup(["script", "style"]):
            t.decompose()
        body = re.sub(r"\s+", " ", soup.get_text(" "))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()
def record_stage(cur, project_id, stage_id, ev_date, note, url):
    cur.execute("""
        insert into project_stage_event (project_id, stage_id, event_date, is_expected, note, source_url)
        values (%s,%s,%s,false,%s,%s)
        on conflict (project_id, stage_id) do update
          set event_date = coalesce(excluded.event_date, project_stage_event.event_date),
              is_expected = false, note = excluded.note, source_url = excluded.source_url
    """, (project_id, stage_id, ev_date, note, url))
    cur.execute("""update project set current_stage_id = %s
                   where id = %s and (current_stage_id is null or current_stage_id < %s)""",
                (stage_id, project_id, stage_id))
def process_source(cur, src):
    cur.execute("select id, last_hash from source_watch where url = %s", (src["url"],))
    row = cur.fetchone()
    if row is None:
        cur.execute("insert into source_watch (name,url,project_id,parser) values (%s,%s,%s,%s) returning id, last_hash",
                    (src["name"], src["url"], src.get("project_id"), src["type"]))
        row = cur.fetchone()
    watch_id, last_hash = row
    resp = fetch(src["url"])
    h = content_hash(resp, src)
    cur.execute("update source_watch set last_checked = now() where id = %s", (watch_id,))
    if h == last_hash:
        return 0
    new_count = 0
    pid = src.get("project_id")
    first_run = last_hash is None
    if src["type"] in ("html_list", "json_api"):
        for it in extract_items(src, resp):
            cur.execute("""
                insert into project_document (project_id, doc_type, title, url, published_on, source_name)
                values (%s,%s,%s,%s,%s,%s) on conflict (project_id, url) do nothing
            """, (pid, classify_doc(it["title"]), it["title"], it["url"], it["date"], src["name"]))
            if cur.rowcount:
                new_count += 1
                st = classify_stage(it["title"])
                if st:
                    record_stage(cur, pid, st, it["date"], it["title"], it["url"])
        if first_run:   # 首次建立基準:移除因初次匯入產生的事件,避免追蹤者收到大量舊通知
            cur.execute("""delete from change_event where project_id=%s and type='new_document'
                           and created_at > now() - interval '5 minutes'""", (pid,))
    else:
        for line in page_text_events(resp):
            st = classify_stage(line)
            if st:
                record_stage(cur, pid, st, parse_date(line), line, src["url"])
        if not first_run:
            cur.execute("insert into change_event (project_id, type, title, source_url) values (%s,'other',%s,%s)",
                        (pid, f"{src['name']} 內容有更新", src["url"]))
            new_count = 1
    cur.execute("update source_watch set last_hash=%s, last_changed=now() where id=%s", (h, watch_id))
    return new_count
def main():
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        for src in SOURCES:
            try:
                with conn.transaction(), conn.cursor() as cur:
                    if not src.get("project_id") and src.get("project_name"):
                        cur.execute("select id from project where name = %s", (src["project_name"],))
                        hit = cur.fetchone()
                        if not hit:
                            print(f"[略過] 找不到計畫「{src['project_name']}」,請先建檔")
                            continue
                        src["project_id"] = hit[0]
                    n = process_source(cur, src)
                print(f"[OK] {src['name']}: 新增 {n}")
            except Exception as e:
                print(f"[ERR] {src['name']}: {e}")
if __name__ == "__main__":
    main()
