
"""Coffee Insight - TESA Top Gun Rally Market Agent.

Run:
    python main.py
    python main.py --forever

Features:
- Automatic appraisal during APPRAISAL
- Automatic offers during ROUND_OPEN
- Wait safely during ROUND_CLEARING
- Dry-run mode (default)
- Persistent submission journal
- No automatic retry of ambiguous POST requests
- Rule-based fallback when event LLM is unavailable

Important:
    ENABLE_SUBMIT=0 -> no trading submissions
    ENABLE_SUBMIT=1 -> allow automatic submissions
"""

import hashlib
import json
import math
import os
import random
import sys
import time

from datetime import datetime
from pathlib import Path

import strategy
from appraisal import appraisal_items, estimate_lots
from llm import LLM
from market import Market
from memory import Memory


# =========================================================
# CONFIGURATION
# =========================================================

HERE = Path(__file__).resolve().parent
LOGS = HERE / "logs"

BAG = 60
POLL_SECONDS = 2.0
MIN_SEND_SECONDS = 8.0

LIVE_SUBMIT = False


# =========================================================
# ENVIRONMENT
# =========================================================

def load_env(path):
    if not path.exists():
        return

    for line in path.read_text(
        encoding="utf-8"
    ).splitlines():

        line = line.strip()

        if not line or line.startswith("#"):
            continue

        if "=" not in line:
            continue

        key, value = line.split("=", 1)

        os.environ.setdefault(
            key.strip(),
            value.strip().strip('"').strip("'"),
        )


# =========================================================
# LOGGING
# =========================================================

def log(event, **data):
    LOGS.mkdir(parents=True, exist_ok=True)

    row = {
        "time": datetime.now().isoformat(
            timespec="seconds"
        ),
        "event": event,
        **data,
    }

    with (
        LOGS / "decisions.jsonl"
    ).open("a", encoding="utf-8") as file:

        file.write(
            json.dumps(
                row,
                ensure_ascii=False,
                default=str,
            ) + "\n"
        )

    short = {
        key: value
        for key, value in data.items()
        if key not in ("offers", "notes", "tv")
    }

    print(
        row["time"][11:],
        event,
        json.dumps(
            short,
            ensure_ascii=False,
            default=str,
        )[:220],
        flush=True,
    )


# =========================================================
# JOURNAL
# =========================================================

def journal_path():
    return LOGS / (
        "submission_journal_live.json"
        if LIVE_SUBMIT
        else "submission_journal_dry.json"
    )


def read_journal():
    path = journal_path()

    if not path.exists():
        return {}

    try:
        data = json.loads(
            path.read_text(encoding="utf-8")
        )

        if not isinstance(data, dict):
            raise ValueError("Invalid journal structure")

        return data

    except (OSError, ValueError) as exc:
        raise RuntimeError(
            f"Cannot read journal: {path}. "
            "Inspect it before continuing."
        ) from exc


def save_journal(journal):
    LOGS.mkdir(parents=True, exist_ok=True)

    path = journal_path()
    temp = path.with_suffix(".tmp")

    with temp.open("w", encoding="utf-8") as file:
        json.dump(
            journal,
            file,
            ensure_ascii=False,
            indent=2,
            default=str,
        )
        file.flush()
        os.fsync(file.fileno())

    os.replace(temp, path)


def mark_submission(journal, key, status, **details):
    journal[key] = {
        "status": status,
        "updated_at": datetime.now().isoformat(),
        **details,
    }
    save_journal(journal)


def already_attempted(journal, key):
    return key in journal


# =========================================================
# GAME IDENTIFICATION
# =========================================================

def game_identity(state):
    market = str(state.get("market", "unknown"))

    for key in ("game_id", "session_id"):
        value = state.get(key)

        if value is not None:
            return f"{market}:{value}"

    lots = [
        (lot.get("lot_id"), lot.get("sample"))
        for lot in state.get("lots", [])
    ]

    payload = json.dumps(
        {
            "market": market,
            "lots": sorted(
                lots,
                key=lambda x: str(x[0]),
            ),
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )

    digest = hashlib.sha256(
        payload.encode("utf-8")
    ).hexdigest()[:16]

    return f"{market}:{digest}"


# =========================================================
# STATE HELPERS
# =========================================================

def seconds_remaining(state):
    value = state.get("seconds_left")

    try:
        result = float(value)

        if not math.isfinite(result):
            return 0.0

        return max(0.0, result)

    except (TypeError, ValueError):
        return 0.0


def server_has_round_offers(state, round_id):
    return any(
        isinstance(offer, dict)
        and offer.get("round_id") == round_id
        for offer in (state.get("my_open_offers") or [])
    )


def validate_offer_batch(offers):
    if not isinstance(offers, list):
        raise ValueError("Offers must be a list")

    for offer in offers:
        if not isinstance(offer, dict):
            raise ValueError("Invalid offer object")

        for field in (
            "rfq_id",
            "lot_id",
            "kg",
            "price_per_kg",
        ):
            if field not in offer:
                raise ValueError(
                    f"Missing field: {field}"
                )

        kg = offer["kg"]
        price = offer["price_per_kg"]

        if (
            isinstance(kg, bool)
            or not isinstance(kg, int)
            or kg <= 0
            or kg % BAG != 0
        ):
            raise ValueError("Invalid quantity")

        if (
            isinstance(price, bool)
            or not isinstance(price, (int, float))
            or not math.isfinite(price)
            or price <= 0
        ):
            raise ValueError("Invalid price")


# =========================================================
# APPRAISAL
# =========================================================

def appraise_once(
    api,
    state,
    rules,
    tv,
    journal,
    game_id,
):
    key = f"{game_id}:appraisal"

    if state.get("appraisal_submitted"):
        if key not in journal:
            mark_submission(
                journal,
                key,
                "SERVER_CONFIRMED",
            )
        return

    if already_attempted(journal, key):
        return

    if seconds_remaining(state) < MIN_SEND_SECONDS:
        return

    items = appraisal_items(
        rules,
        state.get("lots") or [],
        tv,
    )

    if not LIVE_SUBMIT:
        mark_submission(
            journal,
            key,
            "DRY_RUN",
        )

        log(
            "dry_run_appraisal",
            game=game_id,
            n=len(items),
        )
        return

    mark_submission(
        journal,
        key,
        "ATTEMPTING",
    )

    try:
        api.appraise(items)

        mark_submission(
            journal,
            key,
            "ACKNOWLEDGED",
        )

        log(
            "appraisal_acknowledged",
            game=game_id,
        )

    except Exception as exc:
        mark_submission(
            journal,
            key,
            "UNKNOWN",
            error=repr(exc),
        )

        log(
            "appraisal_result_unknown",
            error=repr(exc),
        )


# =========================================================
# OFFER SUBMISSION
# =========================================================

def send_batch_once(
    api,
    offers,
    journal,
    key,
):
    validate_offer_batch(offers)

    if already_attempted(journal, key):
        return None

    if not LIVE_SUBMIT:
        mark_submission(
            journal,
            key,
            "DRY_RUN",
            offers=offers,
        )

        log(
            "dry_run_offers",
            key=key,
            n=len(offers),
            offers=offers,
        )

        return None

    mark_submission(
        journal,
        key,
        "ATTEMPTING",
        offers=offers,
    )

    try:
        # market.py must not retry POST automatically.
        response = api.offer_batch(offers)

        mark_submission(
            journal,
            key,
            "ACKNOWLEDGED",
            offers=offers,
        )

        log(
            "batch_acknowledged",
            key=key,
            n=len(offers),
        )

        return response

    except Exception as exc:
        # Unknown outcome: server might have received it.
        # Do not automatically resend.
        mark_submission(
            journal,
            key,
            "UNKNOWN",
            offers=offers,
            error=repr(exc),
        )

        log(
            "batch_result_unknown",
            key=key,
            error=repr(exc),
        )

        return None


# =========================================================
# ROUND DECISION
# =========================================================

def decide_round(
    api,
    state,
    rules,
    calendar,
    tv,
    rng,
    memory,
    llm,
    journal,
    game_id,
):
    rnd = state.get("round") or {}
    round_id = rnd.get("round_id")

    if not round_id:
        return

    key = f"{game_id}:offers:{round_id}"

    if server_has_round_offers(state, round_id):
        if key not in journal:
            mark_submission(
                journal,
                key,
                "SERVER_CONFIRMED",
            )
        return

    if already_attempted(journal, key):
        return

    remaining = seconds_remaining(state)

    if remaining < MIN_SEND_SECONDS:
        return

    try:
        memory.record_results(
            state.get("last_results") or {}
        )
    except Exception as exc:
        log(
            "memory_results_error",
            error=repr(exc),
        )

    ctx = strategy.Context(
        rules=rules,
        calendar=calendar,
        tv=tv,
        rng=rng,
        memory=memory,
        llm=llm,
        seconds_left=remaining,
    )

    started = time.monotonic()

    try:
        offers, source = strategy.decide(
            state,
            ctx,
        )

    except Exception as exc:
        log(
            "strategy_crashed",
            round=round_id,
            error=repr(exc),
        )
        return

    if not offers:
        # Prevent repeated dry-run calculations.
        if not LIVE_SUBMIT:
            mark_submission(
                journal,
                key,
                "DRY_RUN",
                offers=[],
            )

        log(
            "no_offers",
            round=round_id,
            source=source,
            notes=ctx.notes,
        )
        return

    try:
        validate_offer_batch(offers)

    except ValueError as exc:
        log(
            "invalid_offers",
            round=round_id,
            error=str(exc),
        )
        return

    elapsed = time.monotonic() - started

    if elapsed + MIN_SEND_SECONDS >= remaining:
        log(
            "decision_too_late",
            round=round_id,
            elapsed=round(elapsed, 2),
        )
        return

    response = send_batch_once(
        api,
        offers,
        journal,
        key,
    )

    if response is not None:
        try:
            memory.record_sent(
                round_id,
                offers,
                state,
                tv,
            )
        except Exception as exc:
            log(
                "memory_sent_error",
                error=repr(exc),
            )

    log(
        "round_decision",
        round=round_id,
        source=source,
        proposed=len(offers),
        acknowledged=response is not None,
        kg=sum(o["kg"] for o in offers),
        elapsed=round(
            time.monotonic() - started,
            2,
        ),
        offers=offers,
        notes=ctx.notes,
    )


# =========================================================
# MAIN LOOP
# =========================================================

def play(api, llm, forever=False):
    info = api.calendar()
    rules = info["rules"]
    calendar = info.get("calendar") or []

    journal = read_journal()
    rng = random.Random()

    current_game = None
    memory = None
    tv = {}
    closed_logged = set()

    log(
        "agent_started",
        forever=forever,
        submit_enabled=LIVE_SUBMIT,
        llm_enabled=llm is not None,
    )

    while True:
        try:
            state = api.state()
        except Exception as exc:
            log("state_error", error=repr(exc))
            time.sleep(POLL_SECONDS)
            continue

        phase = state.get("phase")

        # ROUND_CLEARING is an actual server phase.
        # During clearing, wait for market results.
        supported_phases = (
            "APPRAISAL",
            "ROUND_OPEN",
            "ROUND_CLEARING",
            "ROUND_CLOSED",
            "CLOSED",
        )

        if phase not in supported_phases:
            log(
                "waiting_for_market",
                phase=phase,
            )
            time.sleep(POLL_SECONDS)
            continue

        game_id = game_identity(state)

        if game_id != current_game:
            try:
                info = api.calendar()
                rules = info["rules"]
                calendar = info.get("calendar") or []

                tv = estimate_lots(
                    rules,
                    state.get("lots") or [],
                )

            except Exception as exc:
                log(
                    "game_setup_error",
                    error=repr(exc),
                )
                time.sleep(POLL_SECONDS)
                continue

            current_game = game_id

            tag = hashlib.sha256(
                game_id.encode("utf-8")
            ).hexdigest()[:12]

            market_name = str(
                state.get("market", "unknown")
            ).replace("/", "_").replace("\\", "_")

            memory = Memory(
                LOGS / (
                    f"memory-{market_name}-{tag}.json"
                )
            )

            log(
                "new_game",
                game=game_id,
                market=state.get("market"),
                lots=len(state.get("lots") or []),
                tv=tv,
            )

        if phase == "APPRAISAL":
            appraise_once(
                api,
                state,
                rules,
                tv,
                journal,
                game_id,
            )

        elif phase == "ROUND_OPEN":
            if not state.get("paused", False):
                decide_round(
                    api,
                    state,
                    rules,
                    calendar,
                    tv,
                    rng,
                    memory,
                    llm,
                    journal,
                    game_id,
                )

        elif phase == "ROUND_CLEARING":
            # No submissions during clearing.
            pass

        elif phase == "ROUND_CLOSED":
            # Wait for the next round.
            pass

        elif phase == "CLOSED":
            if game_id not in closed_logged:
                closed_logged.add(game_id)

                try:
                    memory.record_results(
                        state.get("last_results") or {}
                    )
                except Exception as exc:
                    log(
                        "memory_close_error",
                        error=repr(exc),
                    )

                log(
                    "market_closed",
                    game=game_id,
                    standings=state.get("standings"),
                )

            if not forever:
                return

        remaining = seconds_remaining(state)

        delay = (
            1.0
            if remaining <= 0
            else min(
                POLL_SECONDS,
                max(0.5, remaining),
            )
        )

        time.sleep(delay)


# =========================================================
# START
# =========================================================

def main():
    global LIVE_SUBMIT

    load_env(HERE / ".env")

    LIVE_SUBMIT = (
        os.environ.get(
            "ENABLE_SUBMIT", "0"
        ).strip() == "1"
    )

    market_url = os.environ.get("MARKET_URL")
    team_key = os.environ.get("TEAM_KEY")

    if not market_url or not team_key:
        raise RuntimeError(
            "MARKET_URL and TEAM_KEY "
            "must be configured in .env"
        )

    if not team_key.isascii():
        raise RuntimeError(
            "TEAM_KEY must contain ASCII "
            "characters only"
        )

    api = Market(market_url, team_key)

    llm = None

    if os.environ.get("USE_LLM", "0") == "1":
        base_url = os.environ.get(
            "LLM_BASE_URL", ""
        )

        model = os.environ.get(
            "LLM_MODEL", ""
        )

        if not base_url or not model:
            raise RuntimeError(
                "Official event LLM Gateway "
                "is not configured"
            )

        llm = LLM(
            base_url,
            model,
            os.environ.get(
                "LLM_API_KEY", ""
            ),
            timeout=float(
                os.environ.get(
                    "LLM_TIMEOUT", "30"
                )
            ),
            thinking=(
                os.environ.get(
                    "LLM_THINKING", "0"
                ) == "1"
            ),
        )

    try:
        play(
            api,
            llm,
            forever="--forever" in sys.argv,
        )
    except KeyboardInterrupt:
        log("agent_stopped_by_user")
    finally:
        api.close()


if __name__ == "__main__":
    main()
