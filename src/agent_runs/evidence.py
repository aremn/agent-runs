"""Is the new version worse, or was it only unlucky?

The verdicts arrive one by one and the question is asked again after each of them. An ordinary
significance test would sooner or later say "worse" about two equal versions. This one may be asked
any number of times: it bets against the claim "the new version is not worse", starting with a
capital of 1. While the claim is true, the capital is not expected to grow, and the chance that it
ever reaches 20 is at most 1/20 (Ville's inequality).
"""

import math
from collections.abc import Iterable

ENOUGH = 20
# A careful bet notices a small drop, a bold one notices a large drop early. The capital is split.
BETS = (0.02, 0.05, 0.1, 0.2, 0.4)


def evidence(verdicts: Iterable[tuple[bool, bool]], share: float) -> float:
    """Take pairs (is the new version, passed) in the order of grading, and return the capital.

    `share` is the probability with which each run went to the new version.
    """
    capital = [1.0] * len(BETS)
    # The pass rate before this run, starting from a guess of 90%.
    passed_before, runs_before = 9, 10
    for is_new, passed in verdicts:
        surprise = passed - passed_before / runs_before
        # Weighted by the share, this is zero on average when both versions are equally good.
        gain = -surprise / share if is_new else surprise / (1 - share)
        rate = passed_before / runs_before
        largest_loss = max((1 - rate) / share, rate / (1 - share))
        capital = [
            min(money * (1 + bet * gain / largest_loss), 1e100)
            for money, bet in zip(capital, BETS, strict=True)
        ]
        passed_before += passed
        runs_before += 1
        if math.fsum(capital) / len(BETS) >= ENOUGH:
            break  # the decision is made, later verdicts cannot take it back
    return math.fsum(capital) / len(BETS)
