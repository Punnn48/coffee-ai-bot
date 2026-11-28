"""
market_watch.py — ดูว่าผู้ซื้อแต่ละรายซื้อไปที่ราคาเท่าไร ทุกรอบ (อ่านอย่างเดียว ไม่ส่งอะไรเข้าตลาด)

รันคู่กับ agent ใน Terminal อีกหน้าต่าง:
    .venv\\Scripts\\python market_watch.py

อ่าน MARKET_URL / TEAM_KEY จาก .env เหมือน main.py · เรียก GET /v1/state ทุก 4 วินาที (agent เรียกราว 1 ครั้ง/วินาที
รวมกันยังต่ำกว่าเพดาน 5 ครั้ง/วินาทีมาก) · เป็นการอ่านข้อมูลเท่านั้น ไม่ได้ยื่น แก้ หรือยกเลิกข้อเสนอ

ทุกครั้งที่รอบจับคู่เสร็จ พิมพ์ตาราง:
  RFQ · ผู้ซื้อ · ประเภท · ต้องการ/ซื้อได้ · จำนวนซอง · ราคาต่ำสุด/เฉลี่ย/สูงสุด (บาท/กก.)
  ≈ตัวคูณตลาด = ราคาเฉลี่ย ÷ TV เฉลี่ยของล็อตเราที่ผ่านสเปก RFQ นั้น
    (วันแข่งทุกทีมได้ล็อตชุดเดียวกัน ราคาจึงเทียบกับ TV ของล็อตเราได้พอประมาณ)
  และซองของเราในรอบนั้น: ตัวคูณที่ยื่น + ผล
สะสมทุกแถวลง logs/market_watch.csv และสรุปต่อผู้ซื้อทั้งเกม
"""
import csv
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

from appraisal import estimate_lots

HERE = Path(__file__).parent
LOGS = HERE / "logs"


def load_env(path):
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


def get(path):
    req = urllib.request.Request(os.environ["MARKET_URL"].rstrip("/") + path,
                                 headers={"Authorization": f"Bearer {os.environ['TEAM_KEY']}"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode("utf-8"))


def passes(sample, spec):
    return (sample["defect_pct"] <= spec["max_defect_pct"] and sample["moisture_pct"] <= spec["max_moisture_pct"]
            and (spec.get("min_screen") is None or sample["screen"] >= spec["min_screen"]))


def main():
    load_env(HERE / ".env")
    LOGS.mkdir(exist_ok=True)
    rules = get("/v1/calendar")["rules"]
    seen, game, tv, lots, specs = set(), None, {}, [], {}
    per_buyer = {}                      # ผู้ซื้อ -> [kg ที่ซื้อ, มูลค่า, จำนวนรอบที่มา, ตัวคูณประมาณ (list)]
    csv_path = LOGS / "market_watch.csv"
    new_file = not csv_path.exists()
    f = open(csv_path, "a", newline="", encoding="utf-8-sig")
    w = csv.writer(f)
    if new_file:
        w.writerow(["time", "round", "rfq_id", "buyer", "buyer_type", "wanted_kg", "bought_kg", "offers",
                    "price_min", "price_avg", "price_max", "approx_market_markup", "my_markup", "my_status"])
    print("กำลังดูตลาด... (Ctrl+C เพื่อหยุด)")
    while True:
        try:
            st = get("/v1/state")
        except (urllib.error.URLError, OSError, json.JSONDecodeError) as e:
            print("อ่านตลาดไม่ได้:", e)
            time.sleep(5)
            continue
        key = tuple(sorted((l["lot_id"], json.dumps(l["sample"], sort_keys=True)) for l in st.get("lots", [])))
        if key != game:
            game, lots = key, st.get("lots", [])
            tv = estimate_lots(rules, lots)
            per_buyer.clear()
            print(f"\n=== เกมใหม่ · TV ล็อตเรา {tv} ===")
        for r in st.get("rfqs") or []:
            specs[r["rfq_id"]] = r["spec"]
        res = st.get("last_results")
        if res and res.get("round_id") and (game, res["round_id"]) not in seen:
            seen.add((game, res["round_id"]))
            mine = {}
            for o in res.get("my_offers") or []:
                mine.setdefault(o["rfq_id"], []).append(
                    (round(o["price_per_kg"] / tv[o["lot_id"]], 3) if o.get("lot_id") in tv else None, o.get("status")))
            print(f"\n--- ผลรอบ {res['round_id']} ({res.get('kind', '')}) ---")
            print(f"{'RFQ':8s} {'ผู้ซื้อ':18s} {'ประเภท':10s} {'ซื้อ/ต้องการ':>12s} {'ซอง':>4s} "
                  f"{'ต่ำสุด':>7s} {'เฉลี่ย':>7s} {'สูงสุด':>7s} {'≈ตัวคูณ':>7s}  ของเรา")
            for row in res.get("market_summary") or []:
                spec = specs.get(row["rfq_id"])
                elig = [tv[l["lot_id"]] for l in lots if spec and passes(l["sample"], spec)] or list(tv.values())
                approx = round(row["price_avg"] / (sum(elig) / len(elig)), 3) if row.get("price_avg") and elig else None
                my = mine.get(row["rfq_id"], [])
                my_txt = " ".join(f"x{m} {s}" for m, s in my)
                fmt = lambda v: f"{v:7.2f}" if isinstance(v, (int, float)) else f"{'-':>7s}"
                print(f"{row['rfq_id']:8s} {str(row.get('buyer'))[:18]:18s} {row['buyer_type']:10s} "
                      f"{row['bought_kg'] // 60:>5d}/{row['wanted_kg'] // 60:<6d} {row.get('offers', ''):>4} "
                      f"{fmt(row.get('price_min'))} {fmt(row.get('price_avg'))} {fmt(row.get('price_max'))} "
                      f"{(f'x{approx:.3f}' if approx else '-'):>7s}  {my_txt}")
                b = per_buyer.setdefault(row.get("buyer"), [0, 0.0, 0, [], row["buyer_type"]])
                b[0] += row["bought_kg"]
                b[1] += (row.get("price_avg") or 0) * row["bought_kg"]
                b[2] += 1
                if approx:
                    b[3].append(approx)
                w.writerow([time.strftime("%H:%M:%S"), res["round_id"], row["rfq_id"], row.get("buyer"), row["buyer_type"],
                            row["wanted_kg"], row["bought_kg"], row.get("offers"), row.get("price_min"), row.get("price_avg"),
                            row.get("price_max"), approx, ";".join(str(m) for m, _ in my), ";".join(str(s) for _, s in my)])
            f.flush()
            print("\nสรุปทั้งเกมต่อผู้ซื้อ (≈ตัวคูณเฉลี่ยที่ตลาดซื้อ):")
            for name, (kg, val, n, mks, bt) in sorted(per_buyer.items(), key=lambda x: x[1][4]):
                avgp = val / kg if kg else 0
                print(f"  {str(name)[:20]:20s} {bt:10s} มา {n} รอบ · ซื้อรวม {kg // 60} กระสอบ · ราคาเฉลี่ย {avgp:6.2f}"
                      + (f" · ≈x{sum(mks) / len(mks):.3f}" if mks else ""))
        time.sleep(4)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass