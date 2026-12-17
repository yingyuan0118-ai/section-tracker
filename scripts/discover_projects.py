"""自動發現新的區段徵收案。環境變數: DATABASE_URL, AUTO_CREATE=1(可選)"""
import csv, io, json, os, re
import psycopg
from crawl_progress import fetch, classify_stage
AUTO_MATCH = 0.85
SUGGEST_MIN = 0.45
AUTO_CREATE = os.getenv("AUTO_CREATE") == "1"
DISCOVERY_SOURCES = [
    {
        "name": "臺北市 開發案清單", "adapter": "csv", "county_code": "A",
        "agency": "臺北市政府地政局土地開發總隊",
        "url": "https://data.taipei/api/frontstage/tpeod/dataset/resource.download"
               "?rid=50ad5cae-010c-4b40-81cd-cff5b636c005",
        "fields": {"key": "序號", "name": "名稱", "area": "面積-公頃", "status": "目前辦理情形"},
        "filter": {"開發方式": "區段徵收"},
    },
]
def to_float(v):
    try:
        return float(re.sub(r"[^\d.]", "", str(v)))
    except ValueError:
        return None
def pull(src):
    r = fetch(src["url"])
    f = src["fields"]
    rows = []
    if src["adapter"] == "csv":
        text = r.content.decode("utf-8-sig", errors="replace")
        for row in csv.DictReader(io.StringIO(text)):
            if all(row.get(k, "").strip() == v for k, v in src.get("filter", {}).items()):
                rows.append(row)
    elif src["adapter"] == "json":
        data = r.json()
        for k in filter(None, src.get("items_path", "").split(".")):
            data = data[k]
        rows = [x for x in data if all(str(x.get(k, "")) == v for k, v in src.get("filter", {}).items())]
    out = []
    for row in rows:
        name = str(row.get(f["name"], "")).strip()
        if not name:
            continue
        out.append({"key": str(row.get(f["key"], name)).strip(), "name": name,
                    "area": to_float(row.get(f["area"])) if f.get("area") else None,
                    "status": str(row.get(f["status"], "")).strip() or None, "raw": row})
    return out
def best_match(cur, county, name):
    cur.execute("""select id, name, similarity(norm_name, norm_name(%s)) s
                   from project where county_code = %s order by s desc limit 1""", (name, county))
    return cur.fetchone()
def handle(cur, src, it):
    cur.execute("select state from project_candidate where source=%s and external_key=%s",
                (src["name"], it["key"]))
    if cur.fetchone():
        cur.execute("""update project_candidate set last_seen=now(), status_text=%s, area_hectare=%s
                       where source=%s and external_key=%s""",
                    (it["status"], it["area"], src["name"], it["key"]))
        return "seen"
    m = best_match(cur, src["county_code"], it["name"]) if src.get("county_code") else None
    sim = m[2] if m else 0
    if m and sim >= AUTO_MATCH:
        cur.execute("""update project set alt_names = array_append(alt_names, %s)
                       where id = %s and not (%s = any(alt_names))""", (it["name"], m[0], it["name"]))
        cur.execute("""insert into project_candidate (source, external_key, name, county_code, agency_name,
                         area_hectare, status_text, source_url, raw, suggested_project_id, similarity, state)
                       values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'merged')""",
                    (src["name"], it["key"], it["name"], src["county_code"], src.get("agency"),
                     it["area"], it["status"], src["url"], json.dumps(it["raw"], ensure_ascii=False), m[0], sim))
        return "matched"
    cur.execute("""insert into project_candidate (source, external_key, name, county_code, agency_name,
                     area_hectare, status_text, source_url, raw, suggested_project_id, similarity)
                   values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) returning id""",
                (src["name"], it["key"], it["name"], src.get("county_code"), src.get("agency"),
                 it["area"], it["status"], src["url"], json.dumps(it["raw"], ensure_ascii=False),
                 m[0] if m and sim >= SUGGEST_MIN else None, sim if m else None))
    cid = cur.fetchone()[0]
    if AUTO_CREATE and src.get("county_code") and sim < SUGGEST_MIN:
        stage = classify_stage(it["status"] or "")
        cur.execute("select approve_candidate(%s, %s)", (cid, stage))
        pid = cur.fetchone()[0]
        cur.execute("update project set needs_review=true, auto_created=true where id=%s", (pid,))
        cur.execute("insert into change_event (project_id, type, title, source_url) values (%s,'new_project',%s,%s)",
                    (pid, f"發現新案:{it['name']}", src["url"]))
        return "created"
    return "candidate"
def main():
    summary = {}
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        for src in DISCOVERY_SOURCES:
            try:
                items = pull(src)
                with conn.transaction(), conn.cursor() as cur:
                    for it in items:
                        res = handle(cur, src, it)
                        summary[res] = summary.get(res, 0) + 1
                print(f"[OK] {src['name']}: {len(items)} 筆")
            except Exception as e:
                print(f"[ERR] {src['name']}: {e}")
        with conn.cursor() as cur:
            cur.execute("select count(*) from project_candidate where state='pending'")
            print("待審核:", cur.fetchone()[0], "| 本次:", summary)
if __name__ == "__main__":
    main()
