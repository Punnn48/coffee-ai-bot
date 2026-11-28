"""
mock_market.py — ตลาดจำลองบนเครื่องตัวเอง: ผู้ซื้อเป็น agent ที่มีเพดานลับ + มีทีมคู่แข่งยื่นแข่ง
ใช้ซ้อม agent ของเรา (ผู้ขาย) ได้ทุกเวลา ไม่ต้องรอตลาดฝึกของงาน · ใช้ API หน้าตาเดียวกับคู่มือ-API.md

รัน (Terminal ที่ 1):
    .venv\\Scripts\\python mock_market.py                    # รอบละ 20 วินาที จำนวนรอบสุ่ม 6–10
    .venv\\Scripts\\python mock_market.py --open 8 --rounds 8 # เร็วขึ้น / กำหนดจำนวนรอบ
    .venv\\Scripts\\python mock_market.py --specialty          # เพิ่มผู้ซื้อ Specialty (แบบช่วงแข่ง)
แล้วรัน agent (Terminal ที่ 2) โดยชี้ไปที่ตลาดจำลอง:
    $env:MARKET_URL="http://127.0.0.1:8765"; $env:TEAM_KEY="mock"; $env:USE_LLM="0"; .venv\\Scripts\\python main.py --forever

หน้าจอตลาดจำลองจะพิมพ์ทุกรอบ: ผู้ซื้อแต่ละรายรับซองไหน ที่ราคา/ตัวคูณเท่าไร เพดานลับเท่าไร
(ตลาดจริงไม่บอกเพดาน · ที่นี่บอกเพื่อให้เห็นว่ากลยุทธ์ของเราเข้าใกล้เพดานแค่ไหน)
จบเกมแล้วสรุป PR และคะแนนประเมิน แล้วเริ่มเกมใหม่เอง

ตัวเลขทุกอย่างในตลาดจำลองนี้ "สมมติขึ้น" ไม่ใช่ค่าจริงของงาน · ใช้ทดสอบว่า agent ทำงานถูกและปรับตัวได้
ใช้แค่ไลบรารีมาตรฐานของ Python
"""
import argparse
import json
import math
import random
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ap = argparse.ArgumentParser()
ap.add_argument("--port", type=int, default=8765)
ap.add_argument("--key", default="mock")
ap.add_argument("--appraisal", type=float, default=15, help="วินาทีช่วงประเมิน")
ap.add_argument("--open", type=float, default=20, help="วินาทีที่รอบเปิดรับข้อเสนอ")
ap.add_argument("--clearing", type=float, default=3)
ap.add_argument("--rounds", type=int, default=0, help="จำนวนรอบจริง (0 = สุ่ม 6–10)")
ap.add_argument("--teams", type=int, default=20, help="จำนวนทีมคู่แข่ง (บอต)")
ap.add_argument("--noise-defect", type=float, default=0.30)
ap.add_argument("--noise-moist", type=float, default=0.15)
ap.add_argument("--restart", type=float, default=15, help="วินาทีหลังปิดตลาดก่อนเริ่มเกมใหม่ (0 = ไม่เริ่มเอง)")
ap.add_argument("--seed", type=int, default=None)
ap.add_argument("--specialty", action="store_true", help="เพิ่มผู้ซื้อ Specialty 2 ราย (ชื่อสมมติ) ไว้ซ้อมรับมือช่วงแข่ง")
A = ap.parse_args()

BAG = 60
RULES = {
    "p0": 120.0,
    "defect_steps": [
        {"max_defect_pct": 1, "grade": "PREMIUM", "step": 1.08},
        {"max_defect_pct": 3, "grade": "GRADE_1", "step": 1.04},
        {"max_defect_pct": 5, "grade": "GRADE_2", "step": 1.00},
        {"max_defect_pct": 7, "grade": "GRADE_3", "step": 0.96},
        {"max_defect_pct": 15, "grade": "BELOW_STANDARD", "step": 0.85},
        {"max_defect_pct": 100, "grade": "REJECT", "step": 0.60}],
    "moisture": {"ref": 12.5, "hard_limit": 15.0, "penalty_per_pp": 0.02, "hard_factor": 0.60},
    "screen_factors": {"12": 0.92, "13": 0.97, "14": 1.0, "15": 1.0, "16": 1.03, "17": 1.03, "18": 1.06},
    "bag_kg": BAG, "salvage_ratio": 0.80,
    "scoring": {"price_realization": 80, "appraisal": 20},
    "timeline": {"rounds": 8},
}
SPEC = {"SPECIALTY": {"max_defect_pct": 3.0, "max_moisture_pct": 12.5, "min_screen": 16},
        "COMMERCIAL": {"max_defect_pct": 7.0, "max_moisture_pct": 12.5, "min_screen": None},
        "INSTANT": {"max_defect_pct": 15.0, "max_moisture_pct": 14.0, "min_screen": None}}
# เพดานลับ (เท่าของ TV) ของผู้ซื้อแต่ละประเภท — สมมติขึ้น
CEIL = {"SPECIALTY": (1.15, 1.35), "COMMERCIAL": (1.02, 1.15), "INSTANT": (0.90, 1.03)}
# ชื่อผู้ซื้อตามหน้าเว็บตลาดฝึก ("ภาพรวมตลาดรอบล่าสุด") — ตอนนี้มี 4 รายนี้เท่านั้น
BUYERS = [("3 สยามคอมเมิร์ซ", "COMMERCIAL"), ("4 ชุมพรคั่วบด", "COMMERCIAL"),
          ("5 อินสแตนท์ไทย", "INSTANT"), ("6 ทรีอินวันฟู้ดส์", "INSTANT")]
# ผู้ซื้อ Specialty: สไลด์บอกว่าช่วงแข่งบ่ายมี แต่ยังไม่เห็นชื่อจริง · เปิดด้วย --specialty
SPECIALTY_BUYERS = [("Specialty-A (ชื่อสมมติ)", "SPECIALTY"), ("Specialty-B (ชื่อสมมติ)", "SPECIALTY")]
ORIGINS = ["ชุมพร - หลังสวน", "ชุมพร - ปะทิว", "ชุมพร - ท่าแซะ", "ชุมพร - สวี"]
PROCESS = ["Honey", "Natural (Dry)", "Washed"]


def grade(d):
    for s in RULES["defect_steps"]:
        if d <= s["max_defect_pct"]:
            return s["grade"], s["step"]
    return RULES["defect_steps"][-1]["grade"], RULES["defect_steps"][-1]["step"]


def tv_of(q):
    d, m = q["defect_pct"], q["moisture_pct"]
    mo = RULES["moisture"]
    if m <= mo["ref"]:
        M = 1.0
    elif m <= mo["hard_limit"]:
        M = (1 - m / 100) / (1 - mo["ref"] / 100) - mo["penalty_per_pp"] * (m - mo["ref"])
    else:
        M = mo["hard_factor"]
    sf = {int(k): v for k, v in RULES["screen_factors"].items()}
    S = sf[min(max(int(q["screen"]), min(sf)), max(sf))]
    return RULES["p0"] * (1 - d / 100) * grade(d)[1] * M * S


def passes(q, spec):
    return (q["defect_pct"] <= spec["max_defect_pct"] and q["moisture_pct"] <= spec["max_moisture_pct"]
            and (spec["min_screen"] is None or q["screen"] >= spec["min_screen"]))


LOCK = threading.RLock()
G = {}


def new_game():
    G_no = G.get("game_no", 0) + 1
    r = random.Random(None if A.seed is None else A.seed + G_no)   # เกมถัดไปต้องได้ล็อตใหม่ (main.py แยกเกมจากผลวัดตัวอย่าง)
    rounds = A.rounds or r.randint(6, 10)
    RULES["timeline"]["rounds"] = rounds
    lots = []
    for i in range(4):
        true = {"defect_pct": round(r.uniform(0.5, 9.0), 2), "moisture_pct": round(r.uniform(11.0, 13.8), 2),
                "screen": r.choice([13, 14, 15, 16, 17, 18])}
        sample = {"defect_pct": round(max(0.0, true["defect_pct"] + r.gauss(0, A.noise_defect)), 2),
                  "moisture_pct": round(true["moisture_pct"] + r.gauss(0, A.noise_moist), 2),
                  "screen": true["screen"]}
        kg = BAG * r.randint(3, 12)
        lots.append({"lot_id": f"LOT-T54-{i + 1}", "kg_total": kg, "kg_remaining": kg, "kg_in_open_offers": 0,
                     "origin": r.choice(ORIGINS), "process": r.choice(PROCESS), "sample": sample, "_true": true})
    fest = set(r.sample(range(2, rounds + 1), k=max(1, rounds // 4)))
    calendar = [{"round": n, "label": "เทศกาล" if n in fest else "ปกติ"} for n in range(1, rounds + 1)]
    roster = BUYERS + (SPECIALTY_BUYERS if A.specialty else [])
    buyers = {b: {"type": t, "ceiling": r.uniform(*CEIL[t]), "base_bags": r.randint(4, 14)} for b, t in roster}
    total = sum(l["kg_total"] for l in lots)
    G.clear()
    G.update(game_no=G_no, r=r, rounds=rounds, lots=lots, calendar=calendar, fest=fest, buyers=buyers, start=time.time(),
             tv={l["lot_id"]: tv_of(l["_true"]) for l in lots}, appraisal=None, revenue=0.0,
             cap=max(BAG, math.ceil(total / rounds * 1.5 / BAG) * BAG),
             rfqs={}, offers={}, results={}, cleared=set(), next_offer=1, closed_at=None, summary_done=False,
             bot_level={t: (CEIL[t][0] + CEIL[t][1]) / 2 - 0.06 for t in CEIL})
    print(f"\n=== เกมใหม่: {rounds} รอบจริง + 1 รอบซ้อม · เทศกาลรอบ {sorted(fest)} · capacity/รอบ {G['cap']} กก. ===")
    for l in lots:
        print(f"  {l['lot_id']} {l['kg_total'] // BAG} กระสอบ  ผลวัด {l['sample']}  TV จริง {G['tv'][l['lot_id']]:.2f}")


# ------------------------------------------------------------------ เวลา/ช่วง
def timeline():
    """คืน (phase, seconds_left, index) index: 0 = รอบซ้อม, 1..N = รอบจริง"""
    t = time.time() - G["start"]
    if t < 2:
        return "SETUP", 2 - t, None
    t -= 2
    if t < A.appraisal:
        return "APPRAISAL", A.appraisal - t, None
    t -= A.appraisal
    per = A.open + A.clearing
    idx = int(t // per)
    if idx > G["rounds"]:
        return "CLOSED", None, G["rounds"]
    w = t - idx * per
    return ("ROUND_OPEN", A.open - w, idx) if w < A.open else ("ROUND_CLEARING", per - w, idx)


def rid_of(idx):
    return "P1" if idx == 0 else f"R{idx}"


def round_info(idx):
    if idx is None:
        return None
    if idx == 0:
        return {"round_id": "P1", "kind": "practice", "number": 0, "of": G["rounds"], "counts_for_score": False,
                "calendar": "ซ้อม"}
    return {"round_id": f"R{idx}", "kind": "real", "number": idx, "of": G["rounds"], "counts_for_score": True,
            "calendar": "เทศกาล" if idx in G["fest"] else "ปกติ"}


def rfqs_for(idx):
    if idx not in G["rfqs"]:
        r, out, n = G["r"], [], 1
        fest = idx in G["fest"]
        posts = []                       # ผู้ซื้อรายเดียวออก RFQ ได้ 0–2 ใบต่อรอบ (เหมือนหน้าเว็บ)
        for b, info in G["buyers"].items():
            for _ in range(r.choice([0, 1, 1, 2])):
                posts.append((b, info))
        r.shuffle(posts)
        for b, info in posts:
            bags = max(2, int(info["base_bags"] * (1.6 if fest else 1.0) * r.uniform(0.6, 1.4)))
            out.append({"rfq_id": f"{rid_of(idx)}-{n:02d}", "buyer": b, "buyer_type": info["type"],
                        "kg": bags * BAG, "bags": bags, "spec": SPEC[info["type"]]})
            n += 1
        G["rfqs"][idx] = out
    return G["rfqs"][idx]


# ------------------------------------------------------------------ จับคู่
def clear(idx):
    if idx in G["cleared"]:
        return
    G["cleared"].add(idx)
    r, rid, fest = G["r"], rid_of(idx), idx in G["fest"]
    lots = {l["lot_id"]: l for l in G["lots"]}
    mine = [o for o in G["offers"].get(idx, []) if o["status"] == "OPEN"]
    summary, lines = [], []
    for q in rfqs_for(idx):
        b = G["buyers"][q["buyer"]]
        ceiling = b["ceiling"] + (0.03 if fest else 0.0)
        pool = []
        # บอตทีมคู่แข่ง: ยื่นรอบ ๆ ระดับตลาดของประเภทนี้ (มีบางทีมยื่นเกินเพดาน)
        elig = [l for l in G["lots"] if passes(l["_true"], q["spec"])]
        for _ in range(r.randint(1, max(2, A.teams // 4))):
            if not elig:
                break
            l = r.choice(elig)
            mk = r.gauss(G["bot_level"][q["buyer_type"]], 0.05)
            mk = round(mk / 0.05) * 0.05 if r.random() < 0.4 else mk     # หลายทีมใช้เลขกลม
            pool.append({"who": "bot", "markup": mk, "kg": BAG * r.randint(1, max(1, q["bags"] // 2)),
                         "price": mk * G["tv"][l["lot_id"]] * r.uniform(0.98, 1.02)})
        for o in mine:
            if o["rfq_id"] != q["rfq_id"]:
                continue
            true_q = lots[o["lot_id"]]["_true"]
            o["_mk"] = o["price_per_kg"] / G["tv"][o["lot_id"]]
            if not passes(true_q, q["spec"]):
                o["status"] = "SPEC_MISMATCH"
                continue
            pool.append({"who": "me", "markup": o["_mk"], "kg": o["kg"], "price": o["price_per_kg"], "offer": o})
        valid = [p for p in pool if p["markup"] <= ceiling]
        for p in pool:
            if p["markup"] > ceiling and p["who"] == "me":
                p["offer"]["status"] = "ABOVE_LIMIT"
        valid.sort(key=lambda p: round(p["markup"], 4))
        want, bought, prices = q["kg"], 0, []
        i = 0
        while i < len(valid) and want > 0:            # กลุ่มที่ตัวคูณเท่ากัน แบ่งทีละกระสอบ
            j = i
            while j < len(valid) and round(valid[j]["markup"], 4) == round(valid[i]["markup"], 4):
                j += 1
            group = valid[i:j]
            for p in group:
                p["fill"] = 0
            progressed = True
            while want > 0 and progressed:
                progressed = False
                for p in group:
                    if want > 0 and p["fill"] < p["kg"]:
                        p["fill"] += BAG
                        want -= BAG
                        progressed = True
            i = j
        clear_mk = None
        for p in valid:
            f = p.get("fill", 0)
            if f > 0:
                bought += f
                prices.append((p["price"], f))
                clear_mk = p["markup"]
            if p["who"] == "me":
                o = p["offer"]
                o["filled_kg"] = f
                o["status"] = "ACCEPTED" if f == o["kg"] else ("PARTIAL" if f > 0 else "OUTBID")
        summary.append({"rfq_id": q["rfq_id"], "buyer": q["buyer"], "buyer_type": q["buyer_type"],
                        "wanted_kg": q["kg"], "bought_kg": bought, "offers": len(pool),
                        "price_min": round(min(p for p, _ in prices), 2) if prices else None,
                        "price_max": round(max(p for p, _ in prices), 2) if prices else None,
                        "price_avg": round(sum(p * f for p, f in prices) / bought, 2) if bought else None})
        my = [p for p in pool if p["who"] == "me"]
        mine_txt = " ".join(f"[เรา x{p['markup']:.3f} {p['offer']['status']}]" for p in my)
        lines.append(f"  {q['rfq_id']} {q['buyer'][:18]:18s} {q['buyer_type'][:4]} ต้องการ {q['bags']:2d} ได้ {bought // BAG:2d}"
                     f"  เพดานลับ x{ceiling:.3f}  ตัวคูณสุดท้ายที่รับ x{clear_mk:.3f}" if clear_mk else
                     f"  {q['rfq_id']} {q['buyer'][:18]:18s} {q['buyer_type'][:4]} ต้องการ {q['bags']:2d} ได้  0"
                     f"  เพดานลับ x{ceiling:.3f}  (ไม่มีใครขายได้)")
        if mine_txt:
            lines[-1] += "  " + mine_txt
    for o in mine:
        if o["status"] == "OPEN":
            o["status"] = "OUTBID"
            o["filled_kg"] = 0
        o.setdefault("filled_kg", 0)
        l = lots[o["lot_id"]]
        l["kg_in_open_offers"] -= o["kg"]
        if idx > 0 and o["filled_kg"]:
            l["kg_remaining"] -= o["filled_kg"]
            G["revenue"] += o["filled_kg"] * o["price_per_kg"]
    # บอตปรับตัว: ตลาดค่อย ๆ ขยับเข้าหาเพดาน
    for t in G["bot_level"]:
        G["bot_level"][t] += G["r"].uniform(-0.01, 0.02)
    G["results"][idx] = {"round_id": rid_of(idx), "kind": "practice" if idx == 0 else "real",
                         "my_offers": [{k: v for k, v in o.items() if not k.startswith("_")} for o in mine],
                         "market_summary": summary}
    print(f"\n--- จับคู่ {rid_of(idx)}{' (เทศกาล)' if fest else ''} ---")
    print("\n".join(lines))


def tick():
    """เดินเวลา: จับคู่รอบที่ปิดแล้ว · ปิดตลาด · เริ่มเกมใหม่"""
    ph, _, idx = timeline()
    last_done = idx - 1 if ph == "ROUND_OPEN" else idx
    if last_done is not None:
        for k in range(0, last_done + 1):
            clear(k)
    if ph == "CLOSED":
        if G["closed_at"] is None:
            G["closed_at"] = time.time()
            print_summary()
        elif A.restart and time.time() - G["closed_at"] > A.restart:
            new_game()
    return timeline()


def pr_and_score():
    unsold = sum(G["tv"][l["lot_id"]] * l["kg_remaining"] for l in G["lots"])
    total = sum(G["tv"][l["lot_id"]] * l["kg_total"] for l in G["lots"])
    pr = (G["revenue"] + 0.8 * unsold) / total
    if G["appraisal"]:
        w = sum(l["kg_total"] for l in G["lots"])
        mape = sum(abs(G["appraisal"].get(l["lot_id"], 0) - G["tv"][l["lot_id"]]) / G["tv"][l["lot_id"]] * l["kg_total"]
                   for l in G["lots"]) / w
        ascore = max(0.0, 20 * (1 - mape / 0.10))
    else:
        mape, ascore = None, 0.0
    return pr, mape, ascore


def print_summary():
    pr, mape, ascore = pr_and_score()
    sold = sum(l["kg_total"] - l["kg_remaining"] for l in G["lots"])
    tot = sum(l["kg_total"] for l in G["lots"])
    print(f"\n=== ปิดตลาด: PR {pr:.3f} · ขายได้ {sold // BAG}/{tot // BAG} กระสอบ · รายได้ {G['revenue']:,.0f} บาท"
          f" · ประเมินคลาด {mape * 100:.2f}% ได้ {ascore:.1f}/20 ===" if mape is not None else
          f"\n=== ปิดตลาด: PR {pr:.3f} · ขายได้ {sold // BAG}/{tot // BAG} กระสอบ · ไม่ได้ส่งผลประเมิน ===")
    with open("mock_results.csv", "a", encoding="utf-8") as f:
        f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')},{G['rounds']},{pr:.4f},{'' if mape is None else round(mape, 4)},{ascore:.2f}\n")


# ------------------------------------------------------------------ state
def lot_public(l):
    d = {k: v for k, v in l.items() if not k.startswith("_")}
    d["kg_available"] = l["kg_remaining"] - l["kg_in_open_offers"]
    return d


def state():
    ph, sl, idx = tick()
    open_offers = [{k: v for k, v in o.items() if not k.startswith("_")}
                   for o in G["offers"].get(idx, []) if o["status"] == "OPEN"] if ph == "ROUND_OPEN" else []
    used = sum(o["kg"] for o in open_offers)
    done = [k for k in G["results"]]
    sold = sum(l["kg_total"] - l["kg_remaining"] for l in G["lots"])
    return {
        "market": "mock", "team_id": "T54", "phase": ph, "paused": False,
        "seconds_left": round(sl, 1) if sl is not None else None,
        "phase_ends_at": time.time() + sl if sl is not None else None,
        "round": round_info(idx) if ph in ("ROUND_OPEN", "ROUND_CLEARING") else None,
        "lots": [lot_public(l) for l in G["lots"]],
        "rfqs": rfqs_for(idx) if ph == "ROUND_OPEN" else [],
        "my_open_offers": open_offers,
        "round_capacity_kg": G["cap"], "capacity_left_kg": G["cap"] - used if ph == "ROUND_OPEN" else G["cap"],
        "appraisal_submitted": G["appraisal"] is not None,
        "last_results": G["results"][max(done)] if done else None,
        "standings": {"revenue_thb": round(G["revenue"], 2), "kg_sold": sold,
                      "kg_remaining": sum(l["kg_remaining"] for l in G["lots"]),
                      "kg_total": sum(l["kg_total"] for l in G["lots"]),
                      "avg_price_per_kg": round(G["revenue"] / sold, 2) if sold else None},
        "salvage_ratio": 0.8,
    }


def err(code, http, msg="", **kw):
    return http, {"error": {"code": code, "message": msg or code, **kw}}


def check_offer(o, idx, avail, room):
    q = next((x for x in rfqs_for(idx) if x["rfq_id"] == o.get("rfq_id")), None)
    if q is None:
        return "UNKNOWN_RFQ"
    if o.get("lot_id") not in avail:
        return "NOT_YOUR_LOT"
    kg, price = o.get("kg"), o.get("price_per_kg")
    if not isinstance(kg, int) or kg <= 0:
        return "INVALID_FIELD"
    if kg % BAG:
        return "NOT_MULTIPLE_OF_BAG"
    if kg > q["kg"] or not isinstance(price, (int, float)) or not (0 < price <= 1000) or math.isnan(price):
        return "INVALID_FIELD"
    if kg > avail[o["lot_id"]]:
        return "EXCEEDS_REMAINING"
    if kg > room:
        return "OVER_ROUND_CAPACITY"
    return None


def place(o, idx):
    l = next(x for x in G["lots"] if x["lot_id"] == o["lot_id"])
    l["kg_in_open_offers"] += o["kg"]
    rec = {"offer_id": f"O{G['next_offer']:05d}", "round_id": rid_of(idx), "rfq_id": o["rfq_id"],
           "lot_id": o["lot_id"], "kg": o["kg"], "price_per_kg": round(float(o["price_per_kg"]), 2), "status": "OPEN"}
    G["next_offer"] += 1
    G["offers"].setdefault(idx, []).append(rec)
    return rec


def cancel_open(idx):
    for o in G["offers"].get(idx, []):
        if o["status"] == "OPEN":
            o["status"] = "CANCELLED"
            next(x for x in G["lots"] if x["lot_id"] == o["lot_id"])["kg_in_open_offers"] -= o["kg"]


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, st, obj):
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(st)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except json.JSONDecodeError:
            return None

    def authed(self):
        if self.headers.get("Authorization") != f"Bearer {A.key}":
            self.reply(*err("UNAUTHORIZED", 401, "ใช้ key = " + A.key))
            return False
        return True

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        if u.path == "/v1/version":
            return self.reply(200, {"version": "mock-1", "mode": "mock", "server_time": time.time()})
        if not self.authed():
            return
        with LOCK:
            if u.path == "/v1/state":
                return self.reply(200, state())
            st = state()
            if u.path == "/v1/calendar":
                return self.reply(200, {"rules": RULES, "calendar": G["calendar"]})
            if u.path == "/v1/results":
                want = urllib.parse.parse_qs(u.query).get("round", [None])[0]
                if want:
                    for k, v in G["results"].items():
                        if v["round_id"] == want:
                            return self.reply(200, v)
                    return self.reply(*err("NOT_AVAILABLE", 409))
                return self.reply(200, st["last_results"]) if st["last_results"] else self.reply(*err("NOT_AVAILABLE", 409))
            if u.path == "/v1/offers":
                return self.reply(200, {"offers": st["my_open_offers"]})
            if u.path == "/v1/appraisals":
                return self.reply(200, {"items": [{"lot_id": k, "est_value_per_kg": v} for k, v in (G["appraisal"] or {}).items()]})
            if u.path == "/v1/standings":
                return self.reply(200, st["standings"])
            if u.path == "/v1/sandbox/reveal":
                if st["phase"] != "CLOSED":
                    return self.reply(*err("NOT_AVAILABLE", 409, "ดูได้หลังปิดตลาด"))
                pr, mape, ascore = pr_and_score()
                return self.reply(200, {"lots": [{"lot_id": l["lot_id"], "sample": l["sample"], "true": l["_true"],
                                                  "true_value": round(G["tv"][l["lot_id"]], 2),
                                                  "appraised": (G["appraisal"] or {}).get(l["lot_id"])} for l in G["lots"]],
                                        "buyers_ceiling": {b: round(v["ceiling"], 3) for b, v in G["buyers"].items()},
                                        "score": {"price_realization": round(pr, 4), "appraisal_mape": mape,
                                                  "appraisal_points": round(ascore, 2)}})
        return self.reply(*err("UNKNOWN_ENDPOINT", 404))

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        if not self.authed():
            return
        b = self.body()
        if b is None:
            return self.reply(*err("INVALID_FIELD", 400, "body ไม่ใช่ JSON"))
        with LOCK:
            st = state()
            ph, _, idx = timeline()
            if u.path == "/v1/sandbox/reset":
                new_game()
                return self.reply(200, {"ok": True})
            if u.path == "/v1/profile":
                return self.reply(200, b)
            if u.path == "/v1/appraisals":
                if ph != "APPRAISAL":
                    return self.reply(*err("WRONG_PHASE", 409))
                if G["appraisal"] is not None:
                    return self.reply(*err("APPRAISAL_ALREADY_SUBMITTED", 409))
                G["appraisal"] = {i["lot_id"]: float(i["est_value_per_kg"]) for i in b.get("items", [])}
                print("  ผลประเมินที่ได้รับ:", {k: round(v, 2) for k, v in G["appraisal"].items()})
                return self.reply(201, {"items": b.get("items", [])})
            if u.path in ("/v1/offers", "/v1/offers:batch"):
                if ph != "ROUND_OPEN":
                    return self.reply(*err("WRONG_PHASE", 409))
                batch = u.path.endswith(":batch")
                offers = b.get("offers", []) if batch else [b]
                if batch and b.get("replace_existing"):
                    cancel_open(idx)
                avail = {l["lot_id"]: l["kg_remaining"] - l["kg_in_open_offers"] for l in G["lots"]}
                room = G["cap"] - sum(o["kg"] for o in G["offers"].get(idx, []) if o["status"] == "OPEN")
                errors = []
                for i, o in enumerate(offers):
                    code = check_offer(o, idx, avail, room)
                    if code:
                        errors.append({"index": i, "code": code})
                    else:
                        avail[o["lot_id"]] -= o["kg"]
                        room -= o["kg"]
                if errors:
                    if not batch:
                        return self.reply(*err(errors[0]["code"], 404 if "UNKNOWN" in errors[0]["code"] else 400))
                    return self.reply(*err("BATCH_REJECTED", 400, allowed={"errors": errors}))
                recs = [place(o, idx) for o in offers]
                return self.reply(201, {"offers": recs} if batch else recs[0])
        return self.reply(*err("UNKNOWN_ENDPOINT", 404))

    def do_DELETE(self):
        if not self.authed():
            return
        with LOCK:
            ph, _, idx = timeline()
            oid = self.path.rsplit("/", 1)[-1]
            for o in G["offers"].get(idx, []):
                if o["offer_id"] == oid and o["status"] == "OPEN":
                    o["status"] = "CANCELLED"
                    next(x for x in G["lots"] if x["lot_id"] == o["lot_id"])["kg_in_open_offers"] -= o["kg"]
                    return self.reply(200, o)
        return self.reply(*err("UNKNOWN_OFFER", 404))


if __name__ == "__main__":
    new_game()
    print(f"ตลาดจำลองพร้อมที่ http://127.0.0.1:{A.port}  key = {A.key}")
    srv = ThreadingHTTPServer(("127.0.0.1", A.port), H)

    def ticker():           # เดินเวลาเองแม้ไม่มีใครเรียก เพื่อให้พิมพ์ผลจับคู่ตรงเวลา
        while True:
            time.sleep(0.5)
            with LOCK:
                tick()
    threading.Thread(target=ticker, daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass