
"""Coffee Insight - Persistent Market Memory.

Stores submitted offers, clearing results, and buyer-level
history. Compatible with the original main.py method names.
"""
import json
from collections import defaultdict
from pathlib import Path


class Memory:
    def __init__(self, path: str):
        self.path = Path(path)
        if self.path.exists():
            data = json.loads(self.path.read_text(encoding="utf-8"))
        else:
            data = {}
        self.sent = data.get("sent", {})
        self.rounds = data.get("rounds", [])

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(
            json.dumps(
                {"sent": self.sent, "rounds": self.rounds},
                ensure_ascii=False, indent=2,
            ),
            encoding="utf-8",
        )
        tmp.replace(self.path)

    def record_sent(
        self, round_id: str, offers: list[dict],
        state: dict, tv: dict
    ) -> None:
        rfqs = {str(r["rfq_id"]): r for r in state["rfqs"]}
        old = {
            (str(o["rfq_id"]), str(o["lot_id"])): o
            for o in self.sent.get(str(round_id), [])
        }
        for offer in offers:
            rfq = rfqs[str(offer["rfq_id"])]
            lot_id = str(offer["lot_id"])
            value = float(tv[lot_id])
            price = float(offer["price_per_kg"])
            record = {
                **offer,
                "buyer": rfq.get("buyer"),
                "buyer_type": rfq.get("buyer_type"),
                "tv": value,
                "markup": round(price / value, 6) if value > 0 else 0,
                "offered_kg": int(offer["kg"]),
            }
            old[(str(offer["rfq_id"]), lot_id)] = record

        self.sent[str(round_id)] = list(old.values())
        self.save()

    def record_results(self, results: dict | None) -> None:
        if not results or not results.get("round_id"):
            return
        rid = str(results["round_id"])
        if any(str(r.get("round_id")) == rid for r in self.rounds):
            return
        self.rounds.append(results)
        self.save()

    def offer_history(self) -> list[dict]:
        history = []
        for rnd in self.rounds:
            rid = str(rnd.get("round_id"))
            sent = {
                (str(o.get("rfq_id")), str(o.get("lot_id"))): o
                for o in self.sent.get(rid, [])
            }
            for result in rnd.get("my_offers") or []:
                key = (
                    str(result.get("rfq_id")),
                    str(result.get("lot_id")),
                )
                original = sent.get(key)
                if original is None:
                    continue
                record = dict(original)
                record["round_id"] = rid
                record["status"] = result.get("status")
                record["filled_kg"] = float(
                    result.get("filled_kg") or 0
                )
                history.append(record)
        return history

    def buyer_stats(self) -> dict:
        stats = defaultdict(lambda: {
            "offers": 0,
            "offered_kg": 0.0,
            "filled_kg": 0.0,
            "won_prices": [],
            "outbid_prices": [],
            "above_limit_prices": [],
            "observations": [],
        })
        for row in self.offer_history():
            buyer = row.get("buyer")
            if not buyer:
                continue
            s = stats[buyer]
            offered = float(
                row.get("offered_kg", row.get("kg", 0))
            )
            filled = float(row.get("filled_kg") or 0)
            status = row.get("status")
            price = row.get("price_per_kg")
            s["offers"] += 1
            s["offered_kg"] += offered
            s["filled_kg"] += filled

            if price is None:
                continue
            price = float(price)
            observation = {
                "price": price,
                "tv": row.get("tv"),
                "lot_id": row.get("lot_id"),
                "status": status,
                "filled_kg": filled,
                "offered_kg": offered,
                "round_id": row.get("round_id"),
            }
            s["observations"].append(observation)

            if status == "ABOVE_LIMIT":
                s["above_limit_prices"].append(price)
            elif status == "OUTBID":
                s["outbid_prices"].append(price)

            if filled > 0:
                s["won_prices"].append(price)

        return dict(stats)

    def summary(self, last: int = 3) -> str:
        lines = []
        recent = self.offer_history()[-max(1, last) * 20:]
        for row in recent:
            lines.append(
                f"{row.get('round_id')} "
                f"buyer={row.get('buyer', '?')} "
                f"type={row.get('buyer_type', '?')} "
                f"lot={row.get('lot_id')} "
                f"price={row.get('price_per_kg')} "
                f"tv={row.get('tv', '?')} "
                f"filled={row.get('filled_kg', 0)}/"
                f"{row.get('offered_kg', row.get('kg', 0))}kg "
                f"status={row.get('status')}"
            )
        return "\n".join(lines) or "none yet"
