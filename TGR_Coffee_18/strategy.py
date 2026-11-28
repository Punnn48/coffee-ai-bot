
"""Coffee Insight - Adaptive Coffee Market Bidding Strategy.

Compatible entry points:
    Context, learn, candidates, rule_plan, llm_plan,
    guard, decide, sell_budget, spec_ok.

The event-provided LLM is supplied through ctx.llm.
No external LLM provider is configured here.
"""
import json
import math
import random
from dataclasses import dataclass, field

from appraisal import NOISE_SD, p_at_most

BAG = 60

# Initial hypotheses: calibrate with practice-market results.
MARKUP = {
    "SPECIALTY": 1.04,
    "COMMERCIAL": 0.97,
    "INSTANT": 0.92,
}
MIN_MARKUP = 0.85
MAX_MARKUP = 1.30
PACE = 2.2

STEP_UP = 0.01
STEP_DOWN = 0.04
STEP_LIMIT = 0.04
CEIL_GAP = 0.02
LAST_ROUND_CUT = 0.00  # Avoid an unvalidated last-round discount
TIE_EPS = 0.004

SPEC_P_MIN = 0.70
SPEC_P_MIN_LAST = 0.70
LLM_BAND = 0.035
MAX_LLM_CANDIDATES = 36

# Change to "normal" to simulate ordinary bidding in practice.
PRACTICE_MODE = "normal"
PROBE_LADDER = (0.00, 0.04, 0.08)

# Strict LLM mode should be enabled only after the
# professor's gateway is available and verified.
REQUIRE_LLM = False

CALENDAR_WEIGHT = [
    (("เทศกาล", "festival", "peak", "สูง", "high"), 1.5),
    (("ต่ำ", "ซบ", "เงียบ", "low", "quiet", "slow"), 0.7),
]


@dataclass
class Context:
    rules: dict
    calendar: list
    tv: dict
    rng: random.Random
    memory: object = None
    llm: object = None
    seconds_left: float = 999
    notes: list = field(default_factory=list)


@dataclass
class Learned:
    markup: dict
    ceiling: dict = field(default_factory=dict)
    accepted: dict = field(default_factory=dict)
    mismatch: set = field(default_factory=set)
    market: dict = field(default_factory=dict)
    history: list = field(default_factory=list)


def clamp(value, low, high):
    return min(high, max(low, value))


def learn(memory) -> Learned:
    """Learn market behavior without treating OUTBID as a ceiling."""
    result = Learned(markup=dict(MARKUP))
    if memory is None:
        return result

    try:
        history = (
            memory.offer_history()
            if hasattr(memory, "offer_history")
            else []
        )

        for row in history:
            if row.get("status") == "SPEC_MISMATCH":
                # RFQ-specific failure is not proof that every buyer of this
                # type rejects this lot.
                result.mismatch.add((row.get("lot_id"), row.get("rfq_id")))

        # Per-type adjustment uses recent, observed outcomes.
        for buyer_type in MARKUP:
            rows = [
                r for r in history
                if r.get("buyer_type") == buyer_type
                and r.get("status") not in (
                    "SPEC_MISMATCH", "CANCELLED", None
                )
            ][-12:]

            if not rows:
                continue

            offered = sum(
                float(r.get("offered_kg", r.get("kg", 0)))
                for r in rows
            )
            filled = sum(
                float(r.get("filled_kg") or 0)
                for r in rows
            )
            ratio = filled / offered if offered > 0 else 0

            baseline = MARKUP[buyer_type]
            if ratio >= 0.9:
                baseline += STEP_UP
            elif ratio <= 0.2:
                baseline -= STEP_DOWN
            elif ratio < 0.5:
                baseline -= STEP_DOWN / 2

            result.markup[buyer_type] = clamp(
                baseline, MIN_MARKUP, MAX_MARKUP
            )
            result.history.append(
                f"{buyer_type}: sold {ratio:.0%}, "
                f"target x{result.markup[buyer_type]:.3f}"
            )

        # Market averages are absolute baht/kg, not TV multipliers.
        for rnd in memory.rounds:
            sums = {}
            for row in rnd.get("market_summary") or []:
                bt = row.get("buyer_type")
                kg = float(row.get("bought_kg") or 0)
                price = row.get("price_avg")
                if not bt or kg <= 0 or price is None:
                    continue
                entry = sums.setdefault(bt, [0.0, 0.0])
                entry[0] += float(price) * kg
                entry[1] += kg
            for bt, (total, kg) in sums.items():
                result.market[bt] = round(total / kg, 2)

    except Exception as exc:
        result.history.append(
            f"learn error: {type(exc).__name__}: {exc}"
        )

    return result


def _learned(ctx: Context) -> Learned:
    result = getattr(ctx, "_learned", None)
    if result is None:
        result = learn(ctx.memory)
        ctx._learned = result
    return result


def markup_for(
    ctx: Context,
    buyer_type: str,
    buyer: str | None = None
) -> float:
    learned = _learned(ctx)
    return clamp(
        learned.markup.get(
            buyer_type, MARKUP.get(buyer_type, 1.0)
        ),
        MIN_MARKUP, MAX_MARKUP
    )


def is_practice(state: dict) -> bool:
    return (state.get("round") or {}).get("kind") == "practice"


def rounds_left(state: dict, ctx: Context) -> int:
    rnd = state["round"]
    total = int(ctx.rules["timeline"]["rounds"])
    if is_practice(state):
        return total
    return max(1, total - int(rnd["number"]) + 1)


def is_last_round(state: dict, ctx: Context) -> bool:
    return not is_practice(state) and rounds_left(state, ctx) <= 1


def spec_ok(
    sample: dict, spec: dict,
    p_min: float = SPEC_P_MIN
) -> bool:
    if (
        spec.get("min_screen") is not None
        and sample["screen"] < spec["min_screen"]
    ):
        return False

    probability = 1.0
    for field, limit_field in (
        ("defect_pct", "max_defect_pct"),
        ("moisture_pct", "max_moisture_pct"),
    ):
        limit = spec.get(limit_field)
        if limit is not None:
            probability *= p_at_most(
                sample[field], limit,
                NOISE_SD.get(field, 0)
            )

    return probability >= p_min


def _label_weight(label) -> float:
    label = str(label or "").lower()
    for keywords, weight in CALENDAR_WEIGHT:
        if any(word in label for word in keywords):
            return weight
    return 1.0


def _calendar_labels(ctx: Context) -> dict:
    labels = {}
    try:
        for event in ctx.calendar or []:
            if not isinstance(event, dict):
                continue
            label = next(
                (
                    event[k]
                    for k in (
                        "label", "calendar", "name",
                        "tag", "event", "type"
                    )
                    if isinstance(event.get(k), str)
                ),
                None,
            )
            numbers = []
            for item in event.get("rounds") or []:
                value = str(item).lstrip("Rr")
                if value.isdigit():
                    numbers.append(int(value))
            for a, b in (
                ("from", "to"), ("start", "end"),
                ("from_round", "to_round")
            ):
                if (
                    isinstance(event.get(a), int)
                    and isinstance(event.get(b), int)
                ):
                    numbers.extend(
                        range(event[a], event[b] + 1)
                    )
            for key in (
                "round", "number", "round_number", "round_id"
            ):
                value = str(event.get(key, "")).lstrip("Rr")
                if value.isdigit():
                    numbers.append(int(value))
            for number in numbers:
                if label is not None:
                    labels[number] = label
    except (TypeError, ValueError):
        return {}
    return labels


def sell_budget(state: dict, ctx: Context) -> dict[str, int]:
    """Target quantities; not a hard requirement to sell."""
    left = rounds_left(state, ctx)
    rnd = state["round"]
    current_weight = _label_weight(rnd.get("calendar"))
    weights = current_weight

    if left > 1:
        labels = _calendar_labels(ctx)
        number = int(rnd.get("number") or 0)
        for future in range(number + 1, number + left):
            weights += _label_weight(labels.get(future))

    result = {}
    for lot in state["lots"]:
        available = int(lot["kg_available"]) // BAG * BAG
        if available < BAG:
            result[lot["lot_id"]] = 0
            continue

        if left <= 1:
            target = available
        else:
            target = math.ceil(
                available * current_weight
                / max(weights, 1)
                * PACE / BAG
            ) * BAG

        result[lot["lot_id"]] = min(
            available, max(BAG, target)
        )
    return result


def candidates(state: dict, ctx: Context) -> list[dict]:
    budget = sell_budget(state, ctx)
    minimum_probability = (
        SPEC_P_MIN_LAST
        if is_last_round(state, ctx)
        else SPEC_P_MIN
    )
    mismatch = _learned(ctx).mismatch
    result = []

    for lot in state["lots"]:
        lot_id = lot["lot_id"]
        if budget.get(lot_id, 0) < BAG:
            continue
        tv = float(ctx.tv.get(lot_id, 0))
        if tv <= 0:
            continue

        for rfq in state["rfqs"]:
            if (lot_id, rfq["rfq_id"]) in mismatch:
                continue
            if not spec_ok(
                lot["sample"], rfq["spec"],
                minimum_probability
            ):
                continue

            maximum = min(
                budget[lot_id],
                int(rfq["kg"]),
                int(state.get("capacity_left_kg", 10**12)),
            ) // BAG
            if maximum <= 0:
                continue

            result.append({
                "lot_id": lot_id,
                "rfq_id": rfq["rfq_id"],
                "buyer": rfq["buyer"],
                "buyer_type": rfq["buyer_type"],
                "rfq_bags": int(rfq["bags"]),
                "max_bags": maximum,
                "tv": tv,
                "markup": round(
                    markup_for(
                        ctx, rfq["buyer_type"], rfq["buyer"]
                    ), 4
                ),
            })
    return result


def buyer_price_target(ctx: Context, c: dict) -> float:
    """Estimate a competitive markup from observations.

    Price observations from other lots are weak evidence.
    OUTBID is not interpreted as a buyer ceiling.
    """
    base = float(c["markup"])
    tv = float(c["tv"])
    if tv <= 0 or ctx.memory is None:
        return base

    if not hasattr(ctx.memory, "buyer_stats"):
        return base

    stats = ctx.memory.buyer_stats().get(c["buyer"])
    if not stats:
        return base

    price = tv * base
    observations = stats.get("observations", [])

    # Prefer observations with comparable estimated TV.
    comparable = []
    for obs in observations:
        old_tv = obs.get("tv")
        if not old_tv:
            continue
        old_tv = float(old_tv)
        if old_tv > 0 and abs(old_tv / tv - 1) <= 0.10:
            comparable.append(obs)

    # Without comparable lots, avoid extrapolating ceilings.
    if not comparable:
        return base

    for obs in comparable[-8:]:
        old_price = float(obs["price"])
        status = obs.get("status")
        if status == "ABOVE_LIMIT":
            price = min(price, old_price * 0.98)
        elif status == "OUTBID":
            price = min(price, old_price * 0.97)

    # Do not overreact to one failure; comparable observations are evidence,
    # not a known buyer ceiling. Keep pricing above the salvage threshold.
    return clamp(price / tv, max(MIN_MARKUP, 0.805), MAX_MARKUP)


def competitive_score(ctx: Context, c: dict) -> float:
    markup = buyer_price_target(ctx, c)
    margin = max(0.0, markup - 0.80)
    demand = math.log1p(max(0, c["rfq_bags"]))
    # Prefer positive expected PR improvement over salvage. Price alone is
    # not enough: weak bids with huge markup should not dominate ordering.
    premium_penalty = math.exp(-4.0 * max(0.0, markup - 1.0))
    return margin * c["tv"] * premium_penalty * (1 + 0.08 * demand)


def rule_plan(
    state: dict, ctx: Context, cands: list[dict]
) -> list[dict]:
    budget = sell_budget(state, ctx)
    initial = dict(budget)
    rfq_left = {
        r["rfq_id"]: int(r["bags"])
        for r in state["rfqs"]
    }
    cut = LAST_ROUND_CUT if is_last_round(
        state, ctx
    ) else 0.0

    # Weighted randomness diversifies bids when many teams use the same starter.
    # The jitter is small: competitive quality still dominates ordering.
    ordered = sorted(
        cands,
        key=lambda c: competitive_score(ctx, c) *
            (0.88 + 0.24 * ctx.rng.random()),
        reverse=True,
    )

    plan = []
    used = set()
    room_bags = max(0, int(state.get("capacity_left_kg", 10**12)) // BAG)

    for fraction in (0.6, 1.0):
        for c in ordered:
            key = (c["lot_id"], c["rfq_id"])
            if key in used:
                continue

            cap = max(
                1,
                math.ceil(
                    initial[c["lot_id"]] / BAG * fraction
                )
            )
            bags = min(
                budget[c["lot_id"]] // BAG,
                rfq_left[c["rfq_id"]],
                cap,
                room_bags,
            )
            if bags <= 0:
                continue

            target = buyer_price_target(ctx, c)
            plan.append({
                "lot_id": c["lot_id"],
                "rfq_id": c["rfq_id"],
                "bags": bags,
                "markup": max(MIN_MARKUP, target - cut),
            })
            used.add(key)
            budget[c["lot_id"]] -= bags * BAG
            rfq_left[c["rfq_id"]] -= bags
            room_bags -= bags
            if room_bags <= 0:
                return plan

    return plan


def probe_plan(
    state: dict, ctx: Context, cands: list[dict]
) -> list[dict]:
    plan = []
    used_rfq = set()
    used_kg = {}
    per_type = {}
    available = {
        l["lot_id"]: int(l["kg_available"])
        for l in state["lots"]
    }

    for c in cands:
        if c["rfq_id"] in used_rfq:
            continue
        buyer_type = c["buyer_type"]
        index = per_type.get(buyer_type, 0)
        if index >= len(PROBE_LADDER):
            continue
        lot_id = c["lot_id"]
        if used_kg.get(lot_id, 0) + BAG > available[lot_id]:
            continue

        plan.append({
            "lot_id": lot_id,
            "rfq_id": c["rfq_id"],
            "bags": 1,
            "markup": clamp(
                MARKUP.get(buyer_type, 1.0)
                + PROBE_LADDER[index],
                MIN_MARKUP, MAX_MARKUP
            ),
        })
        per_type[buyer_type] = index + 1
        used_rfq.add(c["rfq_id"])
        used_kg[lot_id] = used_kg.get(lot_id, 0) + BAG

    return plan


SYSTEM = """You are Coffee Insight, a robusta coffee
sales agent in a sealed-offer competition.

Choose buyer RFQs, quantities and price markups.

Objectives:
1. Maximize competition score, not simply asking price.
2. Sell inventory early when attractive opportunities exist.
3. Learn separately from ABOVE_LIMIT and OUTBID.
4. ABOVE_LIMIT means a rejected price.
5. OUTBID means competing offers were preferred;
   it does not reveal the buyer's exact ceiling.
6. Use market history carefully. Different lots may
   have different values and quality.
7. Consider unsold inventory's terminal value.
8. Avoid unnecessary discounts.
9. Do not invent market observations.
10. Output JSON matching the supplied schema.

The system will independently validate every offer.
"""

SCHEMA = {
    "type": "object",
    "required": ["offers", "reason"],
    "properties": {
        "offers": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["candidate", "bags", "markup"],
                "properties": {
                    "candidate": {"type": "integer"},
                    "bags": {"type": "integer"},
                    "markup": {"type": "number"},
                },
            },
        },
        "reason": {
            "type": "string",
            "maxLength": 300,
        },
    },
}


def _ahead_text(state: dict, ctx: Context) -> str:
    labels = _calendar_labels(ctx)
    number = int(state["round"].get("number") or 0)
    items = [
        f"R{k}:{labels[k]}"
        for k in range(number + 1, number + 4)
        if k in labels
    ]
    return ", ".join(items) or "unknown"


def llm_plan(
    state: dict, ctx: Context, cands: list[dict]
) -> list[dict] | None:
    if ctx.llm is None:
        return None

    time_for_llm = ctx.seconds_left - 8
    if time_for_llm < 3:
        ctx.notes.append("LLM skipped: insufficient time")
        return None

    budget = sell_budget(state, ctx)
    target_bags = sum(budget.values()) // BAG
    capacity = state.get("capacity_left_kg")
    if capacity is not None:
        target_bags = min(
            target_bags, int(capacity) // BAG
        )

    table = []
    # Keep the prompt compact for the shared event gateway.
    llm_cands = sorted(
        enumerate(cands),
        key=lambda pair: competitive_score(ctx, pair[1]),
        reverse=True,
    )[:MAX_LLM_CANDIDATES]
    for index, c in llm_cands:
        table.append({
            "candidate": index,
            "lot_id": c["lot_id"],
            "buyer": c["buyer"],
            "buyer_type": c["buyer_type"],
            "rfq_bags": c["rfq_bags"],
            "max_bags": c["max_bags"],
            "tv": round(c["tv"], 2),
            "learned_markup": round(
                buyer_price_target(ctx, c), 4
            ),
        })

    history = (
        ctx.memory.summary(3)
        if ctx.memory is not None
        else "none"
    )

    user = "\n".join([
        f"Round: {state['round'].get('round_id')}",
        f"Kind: {state['round'].get('kind')}",
        f"Rounds left: {rounds_left(state, ctx)}",
        f"Calendar: {state['round'].get('calendar')}",
        f"Next rounds: {_ahead_text(state, ctx)}",
        f"Target offered bags: {target_bags}",
        f"Capacity left kg: {capacity}",
        f"Minimum markup: {MIN_MARKUP}",
        f"Maximum markup: {MAX_MARKUP}",
        f"Suggested markup band: +/-{LLM_BAND}",
        "Market history:",
        history,
        "Candidates:",
        json.dumps(table, ensure_ascii=False),
        "Choose candidates, bag quantities, and markups.",
        "Each candidate can be selected at most once.",
        "Do not exceed candidate max_bags.",
        "Prioritize positive expected PR gain over unsold salvage (0.80*TV).",
        "ABOVE_LIMIT is a price rejection; OUTBID is competition, not a ceiling.",
        "Avoid high markup without acceptance evidence. Do not discount to 80% automatically.",
        "Use full eligible capacity when it improves expected PR.",
    ])

    try:
        answer = ctx.llm.ask_json(
            SYSTEM, user, SCHEMA,
            timeout=time_for_llm
        )
    except Exception as exc:
        ctx.notes.append(
            f"LLM exception: {type(exc).__name__}"
        )
        return None

    if not isinstance(answer, dict) or not isinstance(
        answer.get("offers"), list
    ):
        ctx.notes.append(
            "LLM failed: "
            + str(getattr(ctx.llm, "last_error", "invalid response"))
        )
        return None

    plan = []
    seen = set()
    allowed_indices = {index for index, _ in llm_cands}
    for item in answer["offers"]:
        try:
            index = int(item["candidate"])
            c = cands[index]
            if index < 0 or index in seen or index not in allowed_indices:
                continue
            bags = int(item["bags"])
            markup = float(item["markup"])
            if bags <= 0 or not math.isfinite(markup):
                continue

            target = buyer_price_target(ctx, c)
            markup = clamp(
                markup,
                max(MIN_MARKUP, target - LLM_BAND),
                min(MAX_MARKUP, target + 0.01)
            )
            plan.append({
                "lot_id": c["lot_id"],
                "rfq_id": c["rfq_id"],
                "bags": min(bags, c["max_bags"]),
                "markup": markup,
            })
            seen.add(index)
        except (
            KeyError, IndexError, TypeError,
            ValueError, OverflowError
        ):
            ctx.notes.append("Invalid LLM offer ignored")

    ctx.notes.append(
        "LLM reason: " + str(answer.get("reason", ""))[:200]
    )
    return plan


def guard(
    state: dict, ctx: Context, plan: list[dict]
) -> list[dict]:
    """Validate quantities, RFQs, specs and prices."""
    lots = {l["lot_id"]: l for l in state["lots"]}
    rfqs = {r["rfq_id"]: r for r in state["rfqs"]}

    capacity = state.get("capacity_left_kg")
    room = (
        int(capacity)
        if capacity is not None
        else 10**12
    )
    lot_left = {
        k: int(l["kg_available"])
        for k, l in lots.items()
    }
    rfq_left = {
        k: int(r["kg"])
        for k, r in rfqs.items()
    }

    minimum_probability = (
        SPEC_P_MIN_LAST
        if is_last_round(state, ctx)
        else SPEC_P_MIN
    )

    offers = []
    seen = set()
    for item in plan:
        try:
            lot_id = item["lot_id"]
            rfq_id = item["rfq_id"]
            lot = lots.get(lot_id)
            rfq = rfqs.get(rfq_id)
            key = (lot_id, rfq_id)

            if lot is None or rfq is None or key in seen:
                continue
            if not spec_ok(
                lot["sample"], rfq["spec"],
                minimum_probability
            ):
                continue

            bags = int(item["bags"])
            markup = float(item["markup"])
            if bags <= 0 or not math.isfinite(markup):
                continue

            kg = min(
                bags * BAG,
                lot_left[lot_id],
                rfq_left[rfq_id],
                room
            ) // BAG * BAG
            if kg < BAG:
                continue

            markup = clamp(
                markup, MIN_MARKUP, MAX_MARKUP
            )
            markup = max(MIN_MARKUP, markup - TIE_EPS)

            tv = float(ctx.tv[lot_id])
            if tv <= 0 or not math.isfinite(tv):
                continue

            # Final Python price guard: the LLM cannot silently push prices
            # far above the buyer-aware target. Still allow a 1% premium.
            buyer_c = {"markup": markup_for(ctx, rfq["buyer_type"], rfq["buyer"]),
                       "tv": tv, "buyer": rfq["buyer"]}
            price_cap = buyer_price_target(ctx, buyer_c) + 0.01
            markup = min(markup, price_cap)
            # Salvage is 80% of TV; use a small buffer for positive PR gain.
            floor_value = max(0.805 * tv, 0.80 * tv)
            explicit = lot.get("min_selling_price", lot.get("min_price_per_kg"))
            try:
                if explicit is not None:
                    floor_value = max(floor_value, float(explicit))
                appraisal = lot.get("est_value_per_kg", lot.get("appraisal_price_per_kg"))
                if appraisal is not None:
                    floor_value = max(floor_value, 0.80 * float(appraisal))
            except (TypeError, ValueError):
                ctx.notes.append(f"Invalid floor/appraisal: {lot_id}")
                continue
            price = round(max(markup * tv, floor_value), 2)
            if not (0 < price <= 1000):
                continue

            offers.append({
                "rfq_id": rfq_id,
                "lot_id": lot_id,
                "kg": kg,
                "price_per_kg": price,
            })
            seen.add(key)
            lot_left[lot_id] -= kg
            rfq_left[rfq_id] -= kg
            room -= kg

        except (
            KeyError, TypeError, ValueError, OverflowError
        ):
            ctx.notes.append("Guard dropped invalid offer")

    return offers


def decide(
    state: dict, ctx: Context
) -> tuple[list[dict], str]:
    """Main entry point called by main.py."""
    learned = learn(ctx.memory)
    ctx._learned = learned

    ctx.notes.append(
        "markups: " + json.dumps(
            learned.markup, ensure_ascii=False
        )
    )

    cands = candidates(state, ctx)
    if not cands:
        return [], "none"

    # Strict mode: no autonomous rule decisions.
    if REQUIRE_LLM and ctx.llm is None:
        ctx.notes.append("LLM required but unavailable")
        return [], "llm-unavailable"

    if is_practice(state) and PRACTICE_MODE != "normal":
        if PRACTICE_MODE == "skip":
            return [], "practice-skip"
        if REQUIRE_LLM:
            ctx.notes.append(
                "Strict LLM mode: no rule-based probing"
            )
        else:
            return guard(
                state, ctx,
                probe_plan(state, ctx, cands)
            ), "probe"

    if ctx.llm is not None:
        plan = llm_plan(state, ctx, cands)
        if plan is not None:
            # LLM choices first; Python fills unused capacity/RFQs.
            # guard() enforces shared inventory, RFQ and capacity limits.
            supplemental = rule_plan(state, ctx, cands)
            offers = guard(state, ctx, plan + supplemental)
            ctx.notes.append(f"LLM proposed {len(plan)}; final valid offers {len(offers)}; "
                             f"kg={sum(x['kg'] for x in offers)}")
            return offers, "llm+adaptive-rules"

    if REQUIRE_LLM:
        ctx.notes.append(
            "LLM unavailable; no offers submitted"
        )
        return [], "llm-unavailable"

    offers = guard(
        state, ctx,
        rule_plan(state, ctx, cands)
    )
    return offers, "rules"
