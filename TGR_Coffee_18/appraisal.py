
"""
Coffee Insight - Appraisal V2
TESA Top Gun Rally 2026

Estimate True Value (TV) from noisy coffee samples.

Features:
- Uses market-published TV formula
- Grade-boundary uncertainty
- Moisture and defect measurement noise
- MAPE-oriented point estimate
- Diagnostic information for risky lots
- Compatible with existing main.py and strategy.py

Required public functions:
    grade
    moisture_factor
    screen_factor
    true_value
    tv_median
    p_at_most
    estimate_lots
    appraisal_items
"""

import math
import logging

LOGGER = logging.getLogger(__name__)

# Measurement noise assumptions in percentage points.
# Calibrate these using multiple completed Sandbox games.
NOISE_SD = {
    "defect_pct": 0.30,
    "moisture_pct": 0.15,
}

# Numerical integration resolution.
DEFECT_GRID_POINTS = 81
MOISTURE_GRID_POINTS = 41

# Number of standard deviations included.
GRID_SIGMA = 4.0

# Flag lots with large uncertainty.
RISK_SPREAD_THRESHOLD = 0.12

# The event uses MAPE for appraisal accuracy.
# The optimal point estimate for expected absolute
# percentage error is a weighted median with weight 1/TV.
OBJECTIVE = "MAPE"


# ============================================================
# VALIDATION
# ============================================================

def _finite(value, name):
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(
            f"{name} must be numeric: {value!r}"
        )

    if not math.isfinite(number):
        raise ValueError(
            f"{name} must be finite"
        )

    return number


def _validate_sample(sample):
    if not isinstance(sample, dict):
        raise ValueError("sample must be a dict")

    defect = _finite(
        sample["defect_pct"], "defect_pct"
    )

    moisture = _finite(
        sample["moisture_pct"], "moisture_pct"
    )

    screen = int(
        _finite(sample["screen"], "screen")
    )

    if not 0 <= defect <= 100:
        raise ValueError(
            "defect_pct outside 0..100"
        )

    if not 0 <= moisture < 100:
        raise ValueError(
            "moisture_pct outside 0..100"
        )

    return {
        "defect_pct": defect,
        "moisture_pct": moisture,
        "screen": screen,
    }


# ============================================================
# OFFICIAL MARKET FORMULA
# ============================================================

def grade(rules: dict, defect_pct: float):
    """Return (grade_name, grade_multiplier)."""
    defect = _finite(
        defect_pct, "defect_pct"
    )

    steps = rules["defect_steps"]

    if not steps:
        raise ValueError(
            "Missing defect_steps"
        )

    for step in steps:
        if defect <= float(
            step["max_defect_pct"]
        ):
            return (
                step["grade"],
                float(step["step"]),
            )

    last = steps[-1]

    return (
        last["grade"],
        float(last["step"]),
    )


def moisture_factor(rules: dict, m: float):
    """Apply the exact published moisture rule."""
    m = _finite(m, "moisture_pct")

    mo = rules["moisture"]

    ref = float(mo["ref"])
    hard_limit = float(
        mo["hard_limit"]
    )

    if m <= ref:
        return 1.0

    if m <= hard_limit:
        return (
            (1.0 - m / 100.0)
            / (1.0 - ref / 100.0)
            - float(
                mo["penalty_per_pp"]
            ) * (m - ref)
        )

    return float(
        mo["hard_factor"]
    )


def screen_factor(rules: dict, screen: int):
    """Apply the exact published screen factors."""
    factors = {
        int(k): float(v)
        for k, v in rules[
            "screen_factors"
        ].items()
    }

    if not factors:
        raise ValueError(
            "Missing screen_factors"
        )

    codes = sorted(factors)

    screen = int(screen)

    selected = min(
        max(screen, codes[0]),
        codes[-1],
    )

    return factors[selected]


def true_value(rules: dict, sample: dict):
    """
    TV = P0 * G(defect) * M(moisture) * S(screen)

    This function calculates the market formula
    for the supplied measurements. It does not
    estimate or remove measurement noise.
    """
    sample = _validate_sample(sample)

    d = sample["defect_pct"]
    m = sample["moisture_pct"]
    s = sample["screen"]

    grade_multiplier = (
        1.0 - d / 100.0
    ) * grade(rules, d)[1]

    value = (
        float(rules["p0"])
        * grade_multiplier
        * moisture_factor(rules, m)
        * screen_factor(rules, s)
    )

    if not math.isfinite(value) or value <= 0:
        raise ValueError(
            f"Invalid calculated TV: {value}"
        )

    return value


# ============================================================
# PROBABILITY GRID
# ============================================================

def _normal_grid(mu, sd, n):
    """
    Deterministic Gaussian quadrature approximation.

    The sample is treated as the center of a
    symmetric measurement-error distribution.
    """
    mu = _finite(mu, "grid mean")
    sd = _finite(sd, "grid sd")

    if sd <= 0:
        return [(mu, 1.0)]

    n = max(3, int(n))

    points = [
        mu + sd * (
            -GRID_SIGMA
            + 2.0 * GRID_SIGMA
            * i / (n - 1)
        )
        for i in range(n)
    ]

    weights = [
        math.exp(
            -0.5 * (
                (point - mu) / sd
            ) ** 2
        )
        for point in points
    ]

    total = sum(weights)

    if total <= 0:
        raise ValueError(
            "Invalid Gaussian weights"
        )

    return [
        (
            min(100.0, max(0.0, point)),
            weight / total,
        )
        for point, weight
        in zip(points, weights)
    ]


def p_at_most(x, limit, sd):
    """
    Probability that the underlying measurement
    is <= limit, assuming Gaussian uncertainty.
    """
    x = _finite(x, "measurement")
    limit = _finite(limit, "limit")
    sd = _finite(sd, "sd")

    if sd <= 0:
        return 1.0 if x <= limit else 0.0

    z = (
        (limit - x)
        / (sd * math.sqrt(2.0))
    )

    return 0.5 * (
        1.0 + math.erf(z)
    )


def _tv_distribution(rules, sample):
    """
    Return (possible_tv, probability) pairs.

    The distribution includes the discontinuities
    caused by grade boundaries and hard moisture
    limits.
    """
    sample = _validate_sample(sample)

    defect_points = _normal_grid(
        sample["defect_pct"],
        NOISE_SD["defect_pct"],
        DEFECT_GRID_POINTS,
    )

    moisture_points = _normal_grid(
        sample["moisture_pct"],
        NOISE_SD["moisture_pct"],
        MOISTURE_GRID_POINTS,
    )

    distribution = []

    screen = sample["screen"]

    for defect, wd in defect_points:
        for moisture, wm in moisture_points:

            value = true_value(
                rules,
                {
                    "defect_pct": defect,
                    "moisture_pct": moisture,
                    "screen": screen,
                },
            )

            distribution.append(
                (value, wd * wm)
            )

    distribution.sort(
        key=lambda item: item[0]
    )

    return distribution


# ============================================================
# ESTIMATORS
# ============================================================

def _weighted_quantile(
    distribution,
    quantile,
    mape_weighted=False,
):
    """
    Weighted quantile of possible True Values.

    For MAPE minimization:
        weights = probability / true_value

    For MAE minimization:
        weights = probability
    """
    if not distribution:
        raise ValueError(
            "Empty TV distribution"
        )

    quantile = min(
        1.0,
        max(0.0, float(quantile)),
    )

    weighted = []

    for value, probability in distribution:
        if value <= 0:
            continue

        weight = (
            probability / value
            if mape_weighted
            else probability
        )

        weighted.append(
            (value, weight)
        )

    total = sum(
        weight
        for _, weight in weighted
    )

    if total <= 0:
        raise ValueError(
            "Invalid TV distribution weights"
        )

    threshold = quantile * total

    cumulative = 0.0

    for value, weight in weighted:
        cumulative += weight

        if cumulative >= threshold:
            return value

    return weighted[-1][0]


def tv_median(rules: dict, sample: dict):
    """
    Estimate TV for MAPE scoring.

    Unlike an ordinary median, a MAPE-weighted
    median gives slightly more importance to
    avoiding percentage errors on lower TVs.
    """
    distribution = _tv_distribution(
        rules, sample
    )

    return _weighted_quantile(
        distribution,
        0.50,
        mape_weighted=(
            OBJECTIVE == "MAPE"
        ),
    )


def tv_mean(rules: dict, sample: dict):
    """Expected TV, useful for diagnostics."""
    distribution = _tv_distribution(
        rules, sample
    )

    return sum(
        value * weight
        for value, weight
        in distribution
    )


# ============================================================
# GRADE UNCERTAINTY
# ============================================================

def grade_probabilities(rules, sample):
    """
    Estimate probability of each official grade.

    This is particularly important near
    defect-step boundaries.
    """
    sample = _validate_sample(sample)

    points = _normal_grid(
        sample["defect_pct"],
        NOISE_SD["defect_pct"],
        DEFECT_GRID_POINTS,
    )

    probabilities = {}

    for defect, weight in points:
        name, _ = grade(rules, defect)

        probabilities[name] = (
            probabilities.get(name, 0.0)
            + weight
        )

    return probabilities


def appraisal_diagnostics(rules, sample):
    """
    Inspect uncertainty and possible grade jumps.

    Returns a dict for logs/debugging.
    """
    sample = _validate_sample(sample)

    distribution = _tv_distribution(
        rules, sample
    )

    estimate = _weighted_quantile(
        distribution,
        0.50,
        mape_weighted=True,
    )

    q10 = _weighted_quantile(
        distribution,
        0.10,
    )

    q90 = _weighted_quantile(
        distribution,
        0.90,
    )

    mean = sum(
        value * weight
        for value, weight
        in distribution
    )

    direct = true_value(
        rules, sample
    )

    grades = grade_probabilities(
        rules, sample
    )

    spread = (
        (q90 - q10) / estimate
        if estimate > 0
        else 0.0
    )

    # Flag uncertainty near grade boundaries.
    max_grade_probability = max(
        grades.values(),
        default=1.0,
    )

    grade_uncertain = (
        max_grade_probability < 0.90
    )

    high_risk = (
        spread >= RISK_SPREAD_THRESHOLD
        or grade_uncertain
    )

    return {
        "sample_tv": round(direct, 2),
        "estimate_tv": round(estimate, 2),
        "mean_tv": round(mean, 2),
        "p10_tv": round(q10, 2),
        "p90_tv": round(q90, 2),
        "spread_ratio": round(spread, 4),
        "grade_probabilities": {
            name: round(probability, 4)
            for name, probability
            in grades.items()
        },
        "grade_uncertain": grade_uncertain,
        "high_risk": high_risk,
    }


# ============================================================
# MAIN INTERFACE
# ============================================================

def estimate_lots(
    rules: dict,
    lots: list[dict],
):
    """
    Estimate each lot once.

    Do not silently replace a failed estimate
    with a different formula. A bad appraisal
    must be visible before submission.
    """
    results = {}

    for lot in lots:
        lot_id = lot["lot_id"]

        try:
            estimate = tv_median(
                rules,
                lot["sample"],
            )

            results[lot_id] = round(
                estimate, 2
            )

            diagnostic = appraisal_diagnostics(
                rules,
                lot["sample"],
            )

            if diagnostic["high_risk"]:
                LOGGER.warning(
                    "High-risk appraisal %s: %s",
                    lot_id,
                    diagnostic,
                )

        except Exception as exc:
            raise ValueError(
                f"Appraisal failed for {lot_id}: "
                f"{exc}"
            ) from exc

    return results


def appraisal_items(
    rules: dict,
    lots: list[dict],
    tv: dict[str, float],
):
    """
    Build the official POST /v1/appraisals payload.

    Grade is derived from the observed sample,
    not from the hidden True Value.
    """
    items = []

    for lot in lots:
        lot_id = lot["lot_id"]

        if lot_id not in tv:
            raise ValueError(
                f"Missing TV for {lot_id}"
            )

        sample = _validate_sample(
            lot["sample"]
        )

        grade_name, _ = grade(
            rules,
            sample["defect_pct"],
        )

        items.append({
            "lot_id": lot_id,
            "grade": grade_name,
            "est_value_per_kg": round(
                _finite(
                    tv[lot_id],
                    f"TV {lot_id}",
                ),
                2,
            ),
        })

    return items
