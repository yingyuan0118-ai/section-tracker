"""監控內政部都委會、土地徵收審議小組的會議預告與紀錄。環境變數: DATABASE_URL"""
import hashlib, io, json, os, re
import psycopg
from bs4 import BeautifulSoup
from pypdf import PdfReader
import discover_projects as dp
from crawl_progress import fetch, parse_date, record_stage
from import_lvr import COUNTIES
dp.AUTO_CREATE = False
NAME2CODE = {v: k for k, v in COUNTIES.items()}
MEETING_SOURCES = [
    {"name": "國土空間及利用審議資訊專區-會議預告", "kind": "notice",
     "adapter": "lud_text", "url": "https://lud.nlma.gov.tw/"},
]
COMMITTEES = "都市計畫委員會|土地徵收審議小組|區域計畫委員會|國家公園計畫委員會|海岸管理審議會"
NOTICE_RE = re.compile(
    r"(\d{4}-\d{2}-\d{2})\([一二三四五六日]\)\s*(?:上午|下午)\s*\d{1,2}:\d{2}\s*(.*?)\s*"
    rf"內政部({COMMITTEES})\s*(.*?)(?=\d{{4}}-\d{{2}}-\d{{2}}\(|$)", re.S)
PASS = ["照案通過", "修正通過", "審議通過", "同意", "准予", "通過"]
HOLD = ["再提會", "暫予保留", "補充", "退回", "不通過", "撤案", "撤回"]
def py_norm(t):
    t = (t or "").replace("臺", "台")
    t = re.sub(r"(區段徵收|開發案|開發區|特定區|地區|附近|計畫|案)", "", t)
    return re.sub(r"[\s()（）]", "", t)
def outcome_near(text, pos, width=200):
    win = text[max(0, pos - 40): pos + width]
    for k in HOLD:
        if k in win:
            return k
    for k in PASS:
        if k in win:
            return "通過"
    return None
def pdf_text(url, max_pages=150):
    r = fetch(url)
    reader = PdfReader(io.BytesIO(r.content))
    return "\n".join((p.extract_text() or "") for p in reader.pages[:max_pages])
def parse_notice_text(text):
    text = re.sub(r"\s+", " ", text)
    return [{"committee": c, "date": parse_date(d), "title": t.strip(" |"), "body": ""}
            for d, _place, c, t in NOTICE_RE.findall(text)]
def pull_lud_text(src):
    r = fetch(src["url"])
    soup = BeautifulSoup(r.text, "lxml")
    for t in soup(["script", "style"]):
        t.decompose()
    items = parse_notice_text(soup.get_text(" "))
    for it in items:
        it["url"] = src["url"]
    if not items:
        print(f"[警告] {src['name']} 沒解析到任何預告,頁面可能需要 JavaScript 渲染(改用 Playwright 或 JSON 端點)")
    return items
def pull_json(src):
    data = fetch(src["url"]).json()
    for k in filter(None, src.get("items_path", "").split(".")):
        data = data[k]
    f = src["fields"]
    return [{"committee": str(x.get(f["committee"], "")), "date": parse_date(str(x.get(f["date"], ""))),
             "title": str(x.get(f["title"], "")), "url": x.get(f["url"]) or src["url"], "body": ""}
            for x in data]
def pull_links(src):
    from urllib.parse import urljoin
    soup = BeautifulSoup(fetch(src["url"]).text, "lxml")
    pat = re.compile(src.get("link_pattern", "會議紀錄"))
    items = []
    for a in soup.find_all("a", href=True):
        title = a.get_text(" ", strip=True)
        if pat.search(title):
            items.append({"committee": src["committee"],
                          "date": parse_date(title) or parse_date(a.parent.get_text(" ")),
                          "title": title, "url": urljoin(src["url"], a["href"]), "body": ""})
    return items
ADAPTERS = {"lud_text": pull_lud_text, "json": pull_json, "links": pull_links}
def load_projects(cur):
    cur.execute("select id, name, alt_names, county_code, current_stage_id from project "
                "where status in ('planned','ongoing')")
    out = []
    for pid, name, alts, county, stage in cur.fetchall():
        keys = {py_norm(n) for n in [name, *(alts or [])] if len(py_norm(n)) >= 3}
        out.append({"id": pid, "name": name, "keys": keys, "county": county, "stage": stage})
    return out
def find_matches(projects, text):
    nt = py_norm(text)
    hits = []
    for p in projects:
        for k in p["keys"]:
            if k in nt:
                hits.append((p, k))
                break
    return hits
def handle_item(cur, src, it, projects):
    kind, committee = src["kind"], it["committee"]
    if not it["title"]:
        return 0
    cur.execute("""insert into committee_meeting (committee, kind, meeting_date, title, url)
                   values (%s,%s,%s,%s,%s) on conflict do nothing returning id""",
                (committee, kind, it["date"], it["title"], it["url"]))
    row = cur.fetchone()
    if not row:
        return 0
    mid = row[0]
    body = it["title"]
    if kind == "minutes" and it["url"] and it["url"].lower().split("?")[0].endswith(".pdf"):
        try:
            body += "\n" + pdf_text(it["url"])
        except Exception as e:
            print(f"  [PDF 失敗] {it['url']}: {e}")
    cur.execute("update committee_meeting set text_hash=%s where id=%s",
                (hashlib.sha256(body.encode()).hexdigest(), mid))
    events = 0
    for p, key in find_matches(projects, body):
        pos = py_norm(body).find(key)
        out = outcome_near(body, min(pos, len(body) - 1)) if kind == "minutes" else None
        snippet = body[max(0, pos - 30): pos + 120].replace("\n", " ")
        cur.execute("""insert into committee_meeting_project (meeting_id, project_id, outcome, snippet)
                       values (%s,%s,%s,%s) on conflict do nothing""", (mid, p["id"], out, snippet))
        if not cur.rowcount:
            continue
        d = it["date"].isoformat() if it["date"] else "日期未定"
        if kind == "notice":
            title = f"{p['name']}:預定 {d} 由{committee}審議"
            etype = "committee_notice"
            if committee == "土地徵收審議小組":
                cur.execute("""insert into project_stage_event (project_id, stage_id, event_date, is_expected, note, source_url)
                               values (%s,5,%s,true,%s,%s) on conflict do nothing""",
                            (p["id"], it["date"], title, it["url"]))
        else:
            title = f"{p['name']}:{committee}會議紀錄" + (f"({out})" if out else "")
            etype = "committee_result"
            if out == "通過":
                stage = 5 if committee == "土地徵收審議小組" else 1 if committee == "都市計畫委員會" else None
                if stage:
                    record_stage(cur, p["id"], stage, it["date"], title, it["url"])
        cur.execute("""insert into change_event (project_id, type, title, detail, source_url)
                       values (%s,%s,%s,%s,%s)""",
                    (p["id"], etype, title, json.dumps({"outcome": out, "snippet": snippet}, ensure_ascii=False),
                     it["url"]))
        events += 1
    names = set(re.findall(r"「([^」]*區段徵收[^」]*)」", body))
    if kind == "notice" and "區段徵收" in it["title"]:
        names.add(it["title"])
    for nm in names:
        nm = nm.strip()[:120]
        if find_matches(projects, nm):
            continue
        county = next((NAME2CODE[c] for c in NAME2CODE if c in body), None)
        dp.handle(cur, {"name": f"會議:{committee}", "county_code": county, "agency": None, "url": it["url"]},
                  {"key": nm, "name": nm, "area": None,
                   "status": f"{committee}議程 {it['date']}", "raw": {"meeting_id": mid}})
    return events
def main():
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        with conn.cursor() as cur:
            projects = load_projects(cur)
        for src in MEETING_SOURCES:
            try:
                items = ADAPTERS[src["adapter"]](src)
                total = 0
                with conn.transaction(), conn.cursor() as cur:
                    for it in items:
                        total += handle_item(cur, src, it, projects)
                print(f"[OK] {src['name']}: {len(items)} 筆議程/紀錄,產生 {total} 則通知事件")
            except Exception as e:
                print(f"[ERR] {src['name']}: {e}")
if __name__ == "__main__":
    main()
