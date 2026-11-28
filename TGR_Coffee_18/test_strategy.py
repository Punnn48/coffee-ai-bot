
"""Coffee Insight - 6-round strategy simulator.

Offline test only. Does not call the market API
or submit real offers.

Run:
    .venv\\Scripts\\python test_strategy.py
"""
import random
from dataclasses import dataclass, field

from strategy import Context, decide, BAG
from memory import Memory


SEED = 42
ROUNDS = 6

# Simulated values, NOT real competition rules.
RULES = {"timeline": {"rounds": ROUNDS}}

BUYERS = [
    {
        "name": "สยามคอมเมิร์ซ",
        "type": "COMMERCIAL",
        "ceiling_ratio": 1.02,
        "competition_ratio": 0.96,
    },
    {
        "name": "ชุมพรคั่วบด",
        "type": "COMMERCIAL",
        "ceiling_ratio": 1.04,
        "competition_ratio": 0.98,
    },
    {
        "name": "อินสแตนท์ไทย",
        "type": "INSTANT",
        "ceiling_ratio": 0.98,
        "competition_ratio": 0.92,
    },
    {
        "name": "ทรีอินวันฟู้ดส์",
        "type": "INSTANT",
        "ceiling_ratio": 1.00,
        "competition_ratio": 0.94,
    },
]

LOTS = [
    {
        "lot_id": "LOT01",
        "kg_available": 1800,
        "sample": {
            "defect_pct": 3.0,
            "moisture_pct": 11.0,
            "screen": 17,
        },
        "tv": 105.0,
    },
    {
        "lot_id": "LOT02",
        "kg_available": 1200,
        "sample": {
            "defect_pct": 6.0,
            "moisture_pct": 11.5,
            "screen": 16,
        },
        "tv": 95.0,
    },
    {
        "lot_id": "LOT03",
        "kg_available": 1200,
        "sample": {
            "defect_pct": 9.0,
            "moisture_pct": 12.0,
            "screen": 15,
        },
        "tv": 85.0,
    },
]


@dataclass
class TestMemory:
    sent: dict = field(default_factory=dict)
    rounds: list = field(default_factory=list)

    def record_sent(self, rid, offers, state, tv):
        rfqs = {
            r["rfq_id"]: r
            for r in state["rfqs"]
        }
        self.sent[rid] = []
        for offer in offers:
            r = rfqs[offer["rfq_id"]]
            self.sent[rid].append({
                **offer,
                "buyer": r["buyer"],
                "buyer_type": r["buyer_type"],
                "tv": tv[offer["lot_id"]],
                "markup": (
                    offer["price_per_kg"]
                    / tv[offer["lot_id"]]
                ),
                "offered_kg": offer["kg"],
            })

    def record_results(self, result):
        self.rounds.append(result)

    def offer_history(self):
        rows = []
        for rnd in self.rounds:
            rid = rnd["round_id"]
            sent = {
                (o["rfq_id"], o["lot_id"]): o
                for o in self.sent.get(rid, [])
            }
            for outcome in rnd["my_offers"]:
                key = (
                    outcome["rfq_id"],
                    outcome["lot_id"],
                )
                if key not in sent:
                    continue
                rows.append({
                    **sent[key],
                    "round_id": rid,
                    "status": outcome["status"],
                    "filled_kg": outcome["filled_kg"],
                })
        return rows

    def buyer_stats(self):
        from collections import defaultdict
        stats = defaultdict(lambda: {
            "observations": []
        })
        for row in self.offer_history():
            stats[row["buyer"]]["observations"].append({
                "price": row["price_per_kg"],
                "tv": row["tv"],
                "status": row["status"],
                "round_id": row["round_id"],
            })
        return dict(stats)

    def summary(self, last=3):
        return "\n".join(
            str(r) for r in self.offer_history()[-last * 10:]
        ) or "none"


def create_state(round_number, inventory):
    rfqs = []
    for i, buyer in enumerate(BUYERS):
        rfqs.append({
            "rfq_id": f"R{round_number}-B{i}",
            "buyer": buyer["name"],
            "buyer_type": buyer["type"],
            "bags": 15,
            "kg": 15 * BAG,
            "spec": {
                "max_defect_pct": 12.0,
                "max_moisture_pct": 13.0,
                "min_screen": 15,
            },
        })

    lots = []
    for original in LOTS:
        remaining = inventory[original["lot_id"]]
        if remaining > 0:
            lots.append({
                "lot_id": original["lot_id"],
                "kg_available": remaining,
                "sample": dict(original["sample"]),
            })

    return {
        "round": {
            "round_id": f"R{round_number}",
            "kind": "competition",
            "number": round_number,
            "calendar": "normal",
        },
        "lots": lots,
        "rfqs": rfqs,
        "capacity_left_kg": 60 * BAG,
    }


def clear_market(state, offers, inventory):
    results = []
    sold_kg = 0
    revenue = 0.0
    buyer_lookup = {
        b["name"]: b for b in BUYERS
    }
    rfq_lookup = {
        r["rfq_id"]: r for r in state["rfqs"]
    }
    tv_lookup = {
        lot["lot_id"]: lot["tv"]
        for lot in LOTS
    }

    for offer in offers:
        rfq = rfq_lookup[offer["rfq_id"]]
        buyer = buyer_lookup[rfq["buyer"]]
        tv = tv_lookup[offer["lot_id"]]
        price = offer["price_per_kg"]

        if price > tv * buyer["ceiling_ratio"]:
            status = "ABOVE_LIMIT"
            filled = 0
        elif price > tv * buyer["competition_ratio"]:
            status = "OUTBID"
            filled = 0
        else:
            status = "FILLED"
            filled = min(
                offer["kg"],
                inventory[offer["lot_id"]],
            )

        inventory[offer["lot_id"]] -= filled
        sold_kg += filled
        revenue += filled * price

        results.append({
            "rfq_id": offer["rfq_id"],
            "lot_id": offer["lot_id"],
            "status": status,
            "kg": offer["kg"],
            "filled_kg": filled,
        })

    return results, sold_kg, revenue


def main():
    rng = random.Random(SEED)
    inventory = {
        lot["lot_id"]: lot["kg_available"]
        for lot in LOTS
    }
    tv = {
        lot["lot_id"]: lot["tv"]
        for lot in LOTS
    }
    memory = TestMemory()

    total_sold = 0
    total_revenue = 0.0

    print("=" * 65)
    print("COFFEE INSIGHT - OFFLINE STRATEGY TEST")
    print("=" * 65)

    for number in range(1, ROUNDS + 1):
        state = create_state(number, inventory)
        ctx = Context(
            rules=RULES,
            calendar=[],
            tv=tv,
            rng=rng,
            memory=memory,
            llm=None,
            seconds_left=120,
        )

        offers, source = decide(state, ctx)
        memory.record_sent(
            state["round"]["round_id"],
            offers, state, tv
        )

        outcomes, sold, revenue = clear_market(
            state, offers, inventory
        )

        memory.record_results({
            "round_id": state["round"]["round_id"],
            "my_offers": outcomes,
            "market_summary": [],
        })

        total_sold += sold
        total_revenue += revenue

        print(f"\nROUND {number} | source={source}")
        for offer, outcome in zip(offers, outcomes):
            print(
                f"  {offer['lot_id']} "
                f"{offer['rfq_id']} "
                f"{offer['price_per_kg']:.2f} THB/kg "
                f"{offer['kg'] // BAG} bags "
                f"=> {outcome['status']}"
            )
        print(
            f"  SOLD: {sold // BAG} bags | "
            f"REVENUE: {revenue:,.2f} THB"
        )

    remaining = sum(inventory.values())
    initial = sum(
        lot["kg_available"] for lot in LOTS
    )

    salvage = sum(
        inventory[lot["lot_id"]] * lot["tv"] * 0.80
        for lot in LOTS
    )

    print("\n" + "=" * 65)
    print("FINAL RESULTS")
    print("=" * 65)
    print(f"Initial bags: {initial // BAG}")
    print(f"Sold bags: {total_sold // BAG}")
    print(f"Remaining bags: {remaining // BAG}")
    print(f"Sell-through: {total_sold / initial:.1%}")
    print(f"Sales revenue: {total_revenue:,.2f} THB")
    print(f"Salvage value: {salvage:,.2f} THB")
    print(
        f"Revenue + salvage: "
        f"{total_revenue + salvage:,.2f} THB"
    )
    print(
        "\nNOTE: This is a simplified simulated market, "
        "not the official competition scoring engine."
    )


if __name__ == "__main__":
    main()
