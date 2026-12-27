"""How often is a good version rolled back, and how many runs does it take to notice a bad one?

Simulated agents with a known pass rate, judged by the same rule as in production.
"""

import random
from statistics import quantiles

from agent_runs.evidence import ENOUGH, evidence

SHARE, OLD, SIMULATIONS, MAX_RUNS = 0.1, 0.9, 500, 10_000


def runs_until_rollback(rng: random.Random, new: float) -> int | None:
    """The number of runs of the new version, or None if it survived."""
    seen = 0

    def verdicts():
        nonlocal seen
        for _ in range(MAX_RUNS):
            is_new = rng.random() < SHARE
            seen += is_new
            yield is_new, rng.random() < (new if is_new else OLD)

    return seen if evidence(verdicts(), SHARE) >= ENOUGH else None


def main() -> None:
    print(f"Old version passes {OLD:.0%}, the new one gets {SHARE:.0%} of the runs")
    for new in (0.9, 0.85, 0.8, 0.7, 0.5):
        rng = random.Random(1)
        results = [runs_until_rollback(rng, new) for _ in range(SIMULATIONS)]
        caught = [seen for seen in results if seen is not None]
        spread = ""
        if len(caught) > SIMULATIONS / 2:
            tenths = quantiles(caught, n=10)
            spread = f", after {tenths[4]:.0f} of its runs (90%: {tenths[8]:.0f})"
        print(f"new {new:.0%}: rolled back {len(caught) / SIMULATIONS:.1%}{spread}", flush=True)


if __name__ == "__main__":
    main()
