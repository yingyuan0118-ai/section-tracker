"""匯入內政部實價登錄(買賣 _a)農地交易到 land_transaction。
用法:
  python import_lvr.py --season 115S3
  python import_lvr.py --season 115S3 --counties H B
  python import_lvr.py --zip ./lvr_landcsv.zip
環境變數: DATABASE_URL
"""
import argparse, hashlib, io, os, re, sys, zipfile
import pandas as pd
import psycopg
import requests
SEASON_URL = ("https://plvr.land.moi.gov.tw/DownloadSeason"
              "?season={season}&type=zip&fileName=lvr_landcsv.zip")
COUNTIES = {
    "A": "臺北市", "B": "臺中市", "C": "基隆市", "D": "臺南市", "E": "高雄市",
    "F": "新北市", "G": "宜蘭縣", "H": "桃園市", "I": "嘉義市", "J": "新竹縣",
    "K": "苗栗縣", "M": "南投縣", "N": "彰化縣", "O": "新竹市", "P": "雲林縣",
    "Q": "嘉義縣", "T": "屏東縣", "U": "花蓮縣", "V": "臺東縣", "W": "金門縣",
    "X": "澎湖縣", "Z": "連江縣",
}
FARM_URBAN_ZONES = {"農業區"}
FARM_NONURBAN_ZONES = {"特定農業區", "一般農業區"}
FARM_USE_KEYWORDS = ("農牧用地",)
COL = {
    "district": "鄉鎮市區", "target": "交易標的", "location": "土地位置建物門牌",
    "area": "土地移轉總面積平方公尺", "urban_zone": "都市土地使用分區",
    "nonurban_zone": "非都市土地使用分區", "nonurban_use": "非都市土地使用編定",
    "date": "交易年月日", "total": "總價元", "unit": "單價元平方公尺",
    "note": "備註", "serial": "編號",
}
def roc_to_date(s):
    s = str(s).strip()
    if not re.fullmatch(r"\d{6,7}", s):
        return None
    s = s.zfill(7)
    try:
        return pd.Timestamp(year=int(s[:3]) + 1911, month=int(s[3:5]), day=int(s[5:7])).date()
    except ValueError:
        return None
def is_farmland(row):
    uz = str(row.get(COL["urban_zone"], "") or "")
    nz = str(row.get(COL["nonurban_zone"], "") or "")
    nu = str(row.get(COL["nonurban_use"], "") or "")
    return uz in FARM_URBAN_ZONES or nz in FARM_NONURBAN_ZONES or any(k in nu for k in FARM_USE_KEYWORDS)
def extract_section(location):
    m = re.search(r"([^\s縣市鄉鎮區]{1,12}?(?:小段|段))", str(location))
    return m.group(1) if m else None
def make_hash(county, serial, date, area, total, location):
    return hashlib.sha256(f"{county}|{serial}|{date}|{area}|{total}|{location}".encode("utf-8")).hexdigest()
def load_zip(args):
    if args.zip:
        return zipfile.ZipFile(args.zip), os.path.basename(args.zip)
    r = requests.get(SEASON_URL.format(season=args.season), headers={"User-Agent": "Mozilla/5.0"}, timeout=120)
    r.raise_for_status()
    return zipfile.ZipFile(io.BytesIO(r.content)), f"season_{args.season}"
def parse_county_csv(zf, name, code, source, pure_land_only=False):
    with zf.open(name) as f:
        df = pd.read_csv(f, dtype=str, encoding="utf-8-sig", keep_default_na=False)
    df = df[df[COL["date"]].str.fullmatch(r"\d{6,7}", na=False)].copy()   # 跳過英文欄名列
    if pure_land_only:
        df = df[df[COL["target"]].str.strip() == "土地"]
    else:
        df = df[df[COL["target"]].str.contains("土地", na=False)]
    df = df[df.apply(is_farmland, axis=1)]
    rows = []
    for _, r in df.iterrows():
        d = roc_to_date(r[COL["date"]])
        if d is None:
            continue
        area = pd.to_numeric(r[COL["area"]], errors="coerce")
        total = pd.to_numeric(r[COL["total"]], errors="coerce")
        unit = pd.to_numeric(r[COL["unit"]], errors="coerce")
        if pd.isna(unit) and pd.notna(total) and pd.notna(area) and area > 0:
            unit = round(total / area, 2)
        if pd.isna(unit) or unit <= 0:
            continue
        land_use = r[COL["nonurban_use"]] or r[COL["nonurban_zone"]] or r[COL["urban_zone"]]
        loc = r[COL["location"]]
        rows.append((code, None, extract_section(loc), loc, land_use, True, d,
                     None if pd.isna(area) else float(area),
                     None if pd.isna(total) else float(total), float(unit),
                     r[COL["note"]] or None, source,
                     make_hash(code, r[COL["serial"]], d, area, total, loc), r[COL["district"]]))
    return rows
INSERT_SQL = """
insert into land_transaction
  (county_code, district_code, section_name, land_no_masked, land_use, is_farmland,
   trade_date, area_sqm, total_price, unit_price_sqm, note, source_file, row_hash)
values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
on conflict (row_hash) do nothing
"""
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--season")
    ap.add_argument("--zip")
    ap.add_argument("--counties", nargs="*")
    ap.add_argument("--pure-land-only", action="store_true", help="只留交易標的為純「土地」(排除房地)")
    args = ap.parse_args()
    if not (args.season or args.zip):
        sys.exit("請指定 --season 或 --zip")
    zf, source = load_zip(args)
    names = {n.lower(): n for n in zf.namelist()}
    targets = [c.upper() for c in (args.counties or COUNTIES.keys())]
    total_read = 0
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn, conn.cursor() as cur:
        district_cache = {}
        for code in targets:
            fname = names.get(f"{code.lower()}_lvr_land_a.csv")
            if not fname:
                print(f"[略過] {code} 無買賣檔")
                continue
            batch = []
            for row in parse_county_csv(zf, fname, code, source, args.pure_land_only):
                key = (code, row[-1])
                if key not in district_cache:
                    cur.execute("select code from district where county_code=%s and name=%s limit 1", key)
                    hit = cur.fetchone()
                    district_cache[key] = hit[0] if hit else None
                batch.append((row[0], district_cache[key], *row[2:-1]))
            cur.executemany(INSERT_SQL, batch)
            print(f"[{code} {COUNTIES[code]}] 農地交易 {len(batch)} 筆")
            total_read += len(batch)
        cur.execute("select count(*) from land_transaction where source_file = %s", (source,))
        print(f"完成:解析 {total_read} 筆,資料庫中此來源共 {cur.fetchone()[0]} 筆")
if __name__ == "__main__":
    main()
