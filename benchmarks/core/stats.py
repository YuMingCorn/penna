"""Pure-Python statistical estimators, confidence intervals, power checks, and Pareto analysis."""

from __future__ import annotations

import math
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

_DEFAULT_Z_95 = 1.959963984540054
_Z_POWER_80 = 0.8416212335729143

__all__ = [
    "ConfidenceInterval",
    "LatencyStats",
    "MultiTrialMetrics",
    "PowerCheck",
    "aggregate_multi_trial",
    "check_paired_power",
    "cluster_adjusted_ci",
    "latency_percentiles",
    "mcnemar_exact_p",
    "paired_bootstrap_ci",
    "pareto_frontier",
    "pass_at_k",
    "pass_hat_k",
    "wilson_ci",
]


@dataclass(frozen=True)
class ConfidenceInterval:
    """Two-sided confidence interval with nominal coverage level."""

    low: float
    high: float
    level: float = 0.95


@dataclass(frozen=True)
class LatencyStats:
    """Summary latency percentiles in seconds."""

    mean_s: float
    p50_s: float
    p95_s: float
    p99_s: float
    max_s: float


@dataclass(frozen=True)
class MultiTrialMetrics:
    """Aggregated multi-trial pass@1, pass@k, pass^k, and cluster-adjusted CI."""

    trials: int
    pass_at_1: float
    pass_at_k: float
    pass_hat_k: float
    k: int
    cluster_ci: ConfidenceInterval


@dataclass(frozen=True)
class PowerCheck:
    """Paired binary evaluation power and minimum detectable lift diagnostic."""

    n_tasks: int
    discordant_rate: float
    ci_half_width_pp: float
    required_n_for_target: int
    target_lift_pp: float
    underpowered: bool
    warning: str


def _z_to_level(z: float) -> float:
    return round(math.erf(z / math.sqrt(2.0)), 6)


def _percentile(sorted_values: Sequence[float], q: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    pos = q * (len(sorted_values) - 1)
    lo = int(math.floor(pos))
    hi = min(len(sorted_values) - 1, lo + 1)
    frac = pos - lo
    return sorted_values[lo] + frac * (sorted_values[hi] - sorted_values[lo])


def pass_at_k(n: int, c: int, k: int) -> float:
    """Compute exact unbiased pass@k = 1 - comb(n - c, k) / comb(n, k)."""
    if n <= 0:
        raise ValueError(f"n must be positive, got {n}")
    if k <= 0 or k > n:
        raise ValueError(f"k must satisfy 1 <= k <= n ({n}), got {k}")
    if c < 0 or c > n:
        raise ValueError(f"c must satisfy 0 <= c <= n ({n}), got {c}")
    if n - c < k:
        return 1.0
    if c == 0:
        return 0.0
    if n <= 500:
        return 1.0 - (math.comb(n - c, k) / math.comb(n, k))
    fail_prob = 1.0
    for i in range(k):
        fail_prob *= (n - c - i) / (n - i)
    return 1.0 - fail_prob


def pass_hat_k(n: int, c: int, k: int) -> float:
    """Compute exact unbiased pass^k = comb(c, k) / comb(n, k)."""
    if n <= 0:
        raise ValueError(f"n must be positive, got {n}")
    if k <= 0 or k > n:
        raise ValueError(f"k must satisfy 1 <= k <= n ({n}), got {k}")
    if c < 0 or c > n:
        raise ValueError(f"c must satisfy 0 <= c <= n ({n}), got {c}")
    if c < k:
        return 0.0
    if c == n:
        return 1.0
    if n <= 500:
        return math.comb(c, k) / math.comb(n, k)
    all_pass_prob = 1.0
    for i in range(k):
        all_pass_prob *= (c - i) / (n - i)
    return all_pass_prob


def wilson_ci(
    passed: int,
    total: int,
    *,
    z: float = _DEFAULT_Z_95,
) -> ConfidenceInterval:
    """Compute the Wilson score confidence interval on [0.0, 1.0]."""
    if total < 0:
        raise ValueError(f"total must be non-negative, got {total}")
    if passed < 0 or passed > total:
        raise ValueError(f"passed must satisfy 0 <= passed <= total ({total}), got {passed}")
    if z <= 0.0:
        raise ValueError(f"z must be positive, got {z}")

    level = _z_to_level(z)
    if total == 0:
        return ConfidenceInterval(low=0.0, high=0.0, level=level)

    p = passed / total
    z2 = z * z
    denom = 1.0 + z2 / total
    center = (p + z2 / (2.0 * total)) / denom
    half = (z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * total)) / total)) / denom
    low = 0.0 if passed == 0 else max(0.0, center - half)
    high = 1.0 if passed == total else min(1.0, center + half)
    return ConfidenceInterval(
        low=low,
        high=high,
        level=level,
    )


def cluster_adjusted_ci(
    task_trial_outcomes: Sequence[Sequence[float]],
    *,
    z: float = _DEFAULT_Z_95,
) -> ConfidenceInterval:
    """Compute clustered SE confidence interval (Evan Miller arXiv:2411.00640).

    Handles K=1 (standard IID SE across tasks) and K>1 (between-task clustered
    variance bounded below by within-task trial sampling variance).
    """
    if z <= 0.0:
        raise ValueError(f"z must be positive, got {z}")
    level = _z_to_level(z)

    clusters: list[list[float]] = [
        [float(x) for x in outcomes]
        for outcomes in task_trial_outcomes
        if len(outcomes) > 0
    ]
    n_clusters = len(clusters)
    if n_clusters == 0:
        return ConfidenceInterval(low=0.0, high=0.0, level=level)

    total_obs = sum(len(c) for c in clusters)
    all_unit = all(0.0 <= x <= 1.0 for c in clusters for x in c)
    grand_mean = sum(sum(c) for c in clusters) / total_obs

    within_var = 0.0
    for c in clusters:
        k_i = len(c)
        if k_i > 1:
            c_mean = sum(c) / k_i
            s2_i = sum((x - c_mean) ** 2 for x in c) / (k_i - 1)
            within_var += k_i * s2_i
    within_se2 = within_var / (total_obs * total_obs) if total_obs > 0 else 0.0

    if n_clusters == 1:
        se2 = within_se2
    else:
        cluster_dev_sq = sum(
            (sum(x - grand_mean for x in c)) ** 2 for c in clusters
        )
        cluster_se2 = (n_clusters / (n_clusters - 1)) * (cluster_dev_sq / (total_obs * total_obs))
        se2 = max(cluster_se2, within_se2)

    half = z * math.sqrt(max(0.0, se2))
    low = grand_mean - half
    high = grand_mean + half
    if all_unit:
        low = max(0.0, low)
        high = min(1.0, high)
    return ConfidenceInterval(low=low, high=high, level=level)


def paired_bootstrap_ci(
    pairs: Sequence[tuple[float, float]],
    *,
    n_boot: int = 2000,
    seed: int = 42,
    alpha: float = 0.05,
) -> ConfidenceInterval:
    """Compute a deterministic percentile bootstrap CI on mean(target - baseline)."""
    if n_boot <= 0:
        raise ValueError(f"n_boot must be positive, got {n_boot}")
    if not (0.0 < alpha < 1.0):
        raise ValueError(f"alpha must be in (0, 1), got {alpha}")

    level = round(1.0 - alpha, 6)
    n = len(pairs)
    if n == 0:
        return ConfidenceInterval(low=0.0, high=0.0, level=level)

    diffs = [float(target) - float(baseline) for baseline, target in pairs]
    rng = random.Random(seed)
    boot_means: list[float] = []
    for _ in range(n_boot):
        total = 0.0
        for _ in range(n):
            total += diffs[rng.randrange(n)]
        boot_means.append(total / n)

    boot_means.sort()
    low = _percentile(boot_means, alpha / 2.0)
    high = _percentile(boot_means, 1.0 - alpha / 2.0)
    return ConfidenceInterval(low=low, high=high, level=level)


def mcnemar_exact_p(b: int, c: int) -> float:
    """Compute exact two-sided McNemar binomial tail p-value for discordant counts (b, c)."""
    if b < 0 or c < 0:
        raise ValueError(f"Discordant counts must be non-negative: b={b}, c={c}")
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    if n <= 1000:
        tail = sum(math.comb(n, i) for i in range(k + 1)) / float(1 << n)
    else:
        log_denom = n * math.log(2.0)
        log_n_fact = math.lgamma(n + 1)
        tail = sum(
            math.exp(log_n_fact - math.lgamma(i + 1) - math.lgamma(n - i + 1) - log_denom)
            for i in range(k + 1)
        )
    return min(1.0, 2.0 * tail)


def check_paired_power(
    n_tasks: int,
    *,
    discordant_rate: float,
    target_lift_pp: float = 5.0,
) -> PowerCheck:
    """Check whether a paired binary benchmark has 80% power at alpha=0.05 for target_lift_pp."""
    if n_tasks < 0:
        raise ValueError(f"n_tasks must be non-negative, got {n_tasks}")
    if not (0.0 <= discordant_rate <= 1.0):
        raise ValueError(f"discordant_rate must be in [0, 1], got {discordant_rate}")
    if not (0.0 < target_lift_pp <= 100.0):
        raise ValueError(f"target_lift_pp must be in (0, 100], got {target_lift_pp}")

    delta = target_lift_pp / 100.0
    if discordant_rate == 0.0:
        required_n = 0
        ci_half_width_pp = 0.0
    else:
        required_n = int(
            math.ceil(((_DEFAULT_Z_95 + _Z_POWER_80) ** 2) * discordant_rate / (delta * delta))
        )
        ci_half_width_pp = (
            round(100.0 * _DEFAULT_Z_95 * math.sqrt(discordant_rate / n_tasks), 2)
            if n_tasks > 0
            else 100.0
        )

    underpowered = n_tasks < required_n
    warning = (
        f"Underpowered paired comparison: N={n_tasks} tasks (95% CI +/-{ci_half_width_pp:.2f}pp) "
        f"is below N={required_n} needed for 80% power to detect a {target_lift_pp:.1f}pp lift "
        f"at discordant rate {discordant_rate:.2f}."
        if underpowered
        else ""
    )
    return PowerCheck(
        n_tasks=n_tasks,
        discordant_rate=discordant_rate,
        ci_half_width_pp=ci_half_width_pp,
        required_n_for_target=required_n,
        target_lift_pp=target_lift_pp,
        underpowered=underpowered,
        warning=warning,
    )


def latency_percentiles(values: Sequence[float]) -> LatencyStats:
    """Compute mean, p50, p95, p99, and max latency in seconds."""
    if not values:
        return LatencyStats(mean_s=0.0, p50_s=0.0, p95_s=0.0, p99_s=0.0, max_s=0.0)
    sorted_vals = sorted(float(v) for v in values)
    return LatencyStats(
        mean_s=round(sum(sorted_vals) / len(sorted_vals), 4),
        p50_s=round(_percentile(sorted_vals, 0.50), 4),
        p95_s=round(_percentile(sorted_vals, 0.95), 4),
        p99_s=round(_percentile(sorted_vals, 0.99), 4),
        max_s=round(sorted_vals[-1], 4),
    )


def pareto_frontier(points: Sequence[tuple[str, float, float]]) -> list[str]:
    """Return names of non-dominated (quality higher, cost lower) points sorted by quality desc."""
    if not points:
        return []
    frontier: list[tuple[str, float, float]] = []
    for idx, (name, quality, cost) in enumerate(points):
        dominated = False
        for jdx, (_, other_q, other_c) in enumerate(points):
            if idx == jdx:
                continue
            if other_q >= quality and other_c <= cost and (other_q > quality or other_c < cost):
                dominated = True
                break
        if not dominated:
            frontier.append((name, quality, cost))
    frontier.sort(key=lambda item: (-item[1], item[2], item[0]))
    return [name for name, _, _ in frontier]


def aggregate_multi_trial(records: Sequence[Mapping[str, object]]) -> MultiTrialMetrics:
    """Group records by task_id and compute pass@1, pass@k, pass^k, and cluster-adjusted CI."""
    if not records:
        return MultiTrialMetrics(
            trials=0,
            pass_at_1=0.0,
            pass_at_k=0.0,
            pass_hat_k=0.0,
            k=0,
            cluster_ci=ConfidenceInterval(low=0.0, high=0.0),
        )

    by_task: dict[str, list[float]] = {}
    for idx, rec in enumerate(records):
        task_id = str(rec.get("task_id") or f"__task_{idx}")
        by_task.setdefault(task_id, []).append(1.0 if bool(rec.get("passed")) else 0.0)

    k = min(len(outcomes) for outcomes in by_task.values())
    p1_vals: list[float] = []
    pk_vals: list[float] = []
    phk_vals: list[float] = []
    for outcomes in by_task.values():
        n_i = len(outcomes)
        c_i = sum(1 for v in outcomes if v >= 0.5)
        p1_vals.append(pass_at_k(n_i, c_i, 1))
        pk_vals.append(pass_at_k(n_i, c_i, k))
        phk_vals.append(pass_hat_k(n_i, c_i, k))

    n_tasks = len(by_task)
    return MultiTrialMetrics(
        trials=len(records),
        pass_at_1=sum(p1_vals) / n_tasks,
        pass_at_k=sum(pk_vals) / n_tasks,
        pass_hat_k=sum(phk_vals) / n_tasks,
        k=k,
        cluster_ci=cluster_adjusted_ci(list(by_task.values())),
    )
