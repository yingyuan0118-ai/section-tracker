"""每日管線調度器。
  python run_pipeline.py                    # 完整執行
  python run_pipeline.py --only crawl_progress
  python run_pipeline.py --skip import_lvr
  python run_pipeline.py --check            # 心跳檢查
環境變數: DATABASE_URL(請用直連或 session 模式);可選 TELEGRAM_BOT_TOKEN、ADMIN_TELEGRAM_CHAT_ID、FORCE_LVR=1
"""
import argparse, os, subprocess, sys, time
from datetime import datetime
from zoneinfo import ZoneInfo
import psycopg
import requests
TZ = ZoneInfo("Asia/Taipei")
PY = sys.executable
HERE = os.path.dirname(os.path.abspath(__file__))
LOCK_KEY = 727001
TAIL = 3000
MATCH_SQL = """
insert into project_transaction (project_id, transaction_id, match_method)
select ps.project_id, t.id, 'section_name'
from project_section ps
join land_transaction t
  on t.county_code = ps.county_code and t.section_name = ps.section_name and t.is_farmland
on conflict do nothing
"""
def current_season():
    n = datetime.now(TZ)
    return f"{n.year - 1911}S{(n.month - 1) // 3 + 1}"
def lvr_due():
    return os.getenv("FORCE_LVR") == "1" or datetime.now(TZ).day in (1, 2, 11, 12, 21, 22)
def script(name, *args):
    return [PY, os.path.join(HERE, name), *args]
STEPS = [
    {"name": "import_lvr", "cmd": script("import_lvr.py", "--season", current_season()), "when": lvr_due, "timeout": 900},
    {"name": "match_transactions", "sql": MATCH_SQL, "timeout": 120},
    {"name": "discover_projects", "cmd": script("discover_projects.py"), "timeout": 300},
    {"name": "monitor_committee", "cmd": script("monitor_committee.py"), "timeout": 600},
    {"name": "crawl_progress", "cmd": script("crawl_progress.py"), "timeout": 900},
    {"name": "send_notifications", "cmd": script("send_notifications.py"), "timeout": 300, "always": True},
]
def alert(text):
    tok, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("ADMIN_TELEGRAM_CHAT_ID")
    print("[ALERT]", text)
    if tok and chat:
        try:
            requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                          json={"chat_id": chat, "text": text[:4000]}, timeout=15)
        except requests.RequestException as e:
            print("告警發送失敗:", e)
def run_step(conn, step):
    t0 = time.time()
    try:
        if "sql" in step:
            with conn.cursor() as cur:
                cur.execute(step["sql"])
                out = f"影響 {cur.rowcount} 列"
            return "ok", time.time() - t0, out
        p = subprocess.run(step["cmd"], capture_output=True, text=True,
                           timeout=step["timeout"], env=os.environ.copy())
        out = ((p.stdout or "") + (p.stderr or ""))[-TAIL:]
        if p.returncode != 0:
            return "failed", time.time() - t0, out
        if "[ERR]" in out or "[警告]" in out:
            return "warn", time.time() - t0, out
        return "ok", time.time() - t0, out
    except subprocess.TimeoutExpired as e:
        raw = e.stdout or b""
        out = (raw.decode(errors="replace") if isinstance(raw, bytes) else raw)[-TAIL:]
        return "timeout", time.time() - t0, out
    except Exception as e:
        return "failed", time.time() - t0, f"{type(e).__name__}: {e}"
def heartbeat(conn):
    with conn.cursor() as cur:
        cur.execute("""select max(finished_at) from pipeline_run
                       where status in ('ok','partial') and finished_at > now() - interval '36 hours'""")
        if cur.fetchone()[0] is None:
            alert("⚠️ 區段徵收追蹤:36 小時內沒有成功的管線執行,請檢查排程是否被停用或延誤。")
            return 1
    print("心跳正常")
    return 0
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", nargs="*")
    ap.add_argument("--skip", nargs="*", default=[])
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--trigger", default=os.getenv("GITHUB_EVENT_NAME", "manual"))
    args = ap.parse_args()
    conn = psycopg.connect(os.environ["DATABASE_URL"], autocommit=True)
    if args.check:
        sys.exit(heartbeat(conn))
    with conn.cursor() as cur:
        cur.execute("select pg_try_advisory_lock(%s)", (LOCK_KEY,))
        if not cur.fetchone()[0]:
            print("另一個管線正在執行,結束。")
            return
        cur.execute("insert into pipeline_run (trigger) values (%s) returning id", (args.trigger,))
        run_id = cur.fetchone()[0]
    results, any_failed = [], False
    for step in STEPS:
        name = step["name"]
        if (args.only and name not in args.only) or name in args.skip:
            continue
        if "when" in step and not step["when"]():
            status, secs, out = "skipped", 0, "非發布日,略過"
        else:
            print(f"▶ {name}")
            status, secs, out = run_step(conn, step)
        if status in ("failed", "timeout"):
            any_failed = True
        results.append((name, status, secs, out))
        print(f"  → {status} ({secs:.1f}s)")
        with conn.cursor() as cur:
            cur.execute("""insert into pipeline_step (run_id, name, status, duration_s, output_tail)
                           values (%s,%s,%s,%s,%s)""", (run_id, name, status, round(secs, 1), out))
    final = "ok" if not any_failed else ("partial" if any(r[1] == "ok" for r in results) else "failed")
    with conn.cursor() as cur:
        cur.execute("update pipeline_run set status=%s, finished_at=now() where id=%s", (final, run_id))
        cur.execute("select pg_advisory_unlock(%s)", (LOCK_KEY,))
    bad = [r for r in results if r[1] in ("failed", "timeout", "warn")]
    if bad:
        lines = [f"{'❌' if s in ('failed','timeout') else '⚠️'} {n}: {s}" for n, s, _, _ in bad]
        tail = next((o for n, s, _, o in bad if s in ("failed", "timeout")), bad[0][3])
        alert(f"區段徵收追蹤管線 #{run_id} 結果:{final}\n" + "\n".join(lines) + f"\n\n{tail[-800:]}")
    sys.exit(1 if any_failed else 0)
if __name__ == "__main__":
    main()
