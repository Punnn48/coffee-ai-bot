
"""Coffee Insight - Read-only strategy test.

Reads the current market state and calculates offers.
Does NOT submit appraisals or offers.
"""

import json
import os
import random

import strategy
from appraisal import estimate_lots
from main import HERE, load_env
from market import Market


def main():
    load_env(HERE / ".env")

    api = Market(
        os.environ["MARKET_URL"],
        os.environ["TEAM_KEY"],
    )

    try:
        info = api.calendar()
        state = api.state()

        rules = info["rules"]
        calendar = info.get("calendar") or []
        tv = estimate_lots(rules, state["lots"])

        ctx = strategy.Context(
            rules=rules,
            calendar=calendar,
            tv=tv,
            rng=random.Random(42),
            memory=None,
            llm=None,
            seconds_left=60,
        )

        print("\n=== COFFEE INSIGHT TEST ===")
        print("Phase:", state.get("phase"))
        print("Round:", (state.get("round") or {}).get("round_id"))
        print("Capacity:", state.get("capacity_left_kg"))

        print("\n=== ELIGIBLE CANDIDATES ===")
        cands = strategy.candidates(state, ctx)

        for candidate in cands:
            print(
                candidate["lot_id"],
                "->",
                candidate["rfq_id"],
                "|",
                candidate["buyer_type"],
                "| max bags:",
                candidate["max_bags"],
            )

        print("\n=== AGENT DECISION ===")
        offers, source = strategy.decide(state, ctx)

        print("Source:", source)
        print(json.dumps(
            offers,
            ensure_ascii=False,
            indent=2,
        ))

        total_kg = sum(o["kg"] for o in offers)
        total_value = sum(
            o["kg"] * o["price_per_kg"]
            for o in offers
        )

        capacity = state.get("capacity_left_kg")

        print("\n=== SUMMARY ===")
        print("Offers:", len(offers))
        print("Total kg:", total_kg)
        print("Total bags:", total_kg // 60)
        print("Proposed value:", round(total_value, 2))

        if capacity is not None:
            assert total_kg <= capacity, (
                "ERROR: Capacity exceeded!"
            )

        assert all(
            o["kg"] > 0 and o["kg"] % 60 == 0
            for o in offers
        ), "ERROR: Invalid bag quantity!"

        print("Safety checks: PASSED")
        print("No offers were submitted.")

    finally:
        api.close()


if __name__ == "__main__":
    main()
