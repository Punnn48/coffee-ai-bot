"""list_buyers.py — ดึงชื่อผู้ซื้อทุกรายที่ตลาดส่งมาจริง (อ่านอย่างเดียว)
รัน:  .venv\\Scripts\\python list_buyers.py
บันทึกผลลง logs\\buyers.txt ด้วย (ส่งไฟล์นี้ได้ ไม่มี key อยู่ในนั้น)
"""
import json
import os
import urllib.request
from pathlib import Path

HERE = Path(__file__).parent
for line in (HERE / ".env").read_text(encoding="utf-8").splitlines():
    if "=" in line and not line.lstrip().startswith("#"):
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


def get(path):
    req = urllib.request.Request(os.environ["MARKET_URL"].rstrip("/") + path,
                                 headers={"Authorization": f"Bearer {os.environ['TEAM_KEY']}"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        print(f"อ่าน {path} ไม่ได้: {e}")
        return {}


buyers = {}
st = get("/v1/state")
print("phase:", st.get("phase"), "· round:", (st.get("round") or {}).get("round_id"))
for r in st.get("rfqs") or []:
    buyers[r["buyer"]] = r["buyer_type"]
for r in ((st.get("last_results") or {}).get("market_summary") or []):
    buyers[r["buyer"]] = r["buyer_type"]
res = get("/v1/results")
for r in res.get("market_summary") or []:
    buyers[r["buyer"]] = r["buyer_type"]

lines = [f"{name}\t{bt}\t{json.dumps(name)}" for name, bt in sorted(buyers.items())]
print(f"\nพบผู้ซื้อ {len(buyers)} ราย:")
print("\n".join(lines) if lines else "ยังไม่พบ (ลองรันตอนรอบเปิดหรือหลังจบรอบแรก)")
(HERE / "logs").mkdir(exist_ok=True)
(HERE / "logs" / "buyers.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
print("\nบันทึกแล้วที่ logs\\buyers.txt")
