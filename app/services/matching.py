"""
Secret Santa assignment with "these two must not draw each other" pairs.

An assignment gives every participant exactly one receiver: nobody draws themselves and no
excluded pair draws each other (in either direction). Finding one is a perfect matching in the
giver -> receiver graph, so whether one exists is decided exactly, not by trial and error.
"""

import random
from typing import Dict, FrozenSet, Iterable, List, Optional, Sequence, Set, Tuple

Pair = FrozenSet[int]

# Random shuffles tried first: each valid assignment is then equally likely.
SHUFFLE_ATTEMPTS = 2000


def normalize_pairs(pairs: Iterable[Sequence[int]]) -> Set[Pair]:
    return {frozenset(pair) for pair in pairs if len(set(pair)) == 2}


def _allowed(giver: int, receiver: int, excluded: Set[Pair]) -> bool:
    return giver != receiver and frozenset((giver, receiver)) not in excluded


def _matching(ids: List[int], excluded: Set[Pair], rng: Optional[random.Random]) -> Dict[int, int]:
    """Maximum giver -> receiver matching (augmenting paths); neighbours are shuffled when rng is given."""
    options = {giver: [r for r in ids if _allowed(giver, r, excluded)] for giver in ids}
    if rng:
        for receivers in options.values():
            rng.shuffle(receivers)
    receiver_of: Dict[int, int] = {}
    giver_of: Dict[int, int] = {}

    def augment(giver: int, seen: Set[int]) -> bool:
        for receiver in options[giver]:
            if receiver in seen:
                continue
            seen.add(receiver)
            if receiver not in giver_of or augment(giver_of[receiver], seen):
                giver_of[receiver] = giver
                receiver_of[giver] = receiver
                return True
        return False

    order = list(ids)
    if rng:
        rng.shuffle(order)
    for giver in order:
        augment(giver, set())
    return receiver_of


def is_feasible(ids: Sequence[int], pairs: Iterable[Sequence[int]]) -> bool:
    """Whether a valid assignment exists for these participants and excluded pairs."""
    ids = list(ids)
    if len(ids) < 2:
        return False
    return len(_matching(ids, normalize_pairs(pairs), None)) == len(ids)


def assign(ids: Sequence[int], pairs: Iterable[Sequence[int]], rng: Optional[random.Random] = None) -> Optional[Dict[int, int]]:
    """
    Return {giver: receiver} respecting the excluded pairs, or None if no assignment exists.

    Uniformly random shuffles are tried first; with very tight constraints a randomized
    perfect matching is used instead.
    """
    rng = rng or random.SystemRandom()
    ids = list(ids)
    excluded = normalize_pairs(pairs)
    if len(ids) < 2:
        return None
    for _ in range(SHUFFLE_ATTEMPTS):
        receivers = ids[:]
        rng.shuffle(receivers)
        if all(_allowed(g, r, excluded) for g, r in zip(ids, receivers)):
            return dict(zip(ids, receivers))
    matching = _matching(ids, excluded, rng)
    return matching if len(matching) == len(ids) else None


def pairs_within(ids: Iterable[int], pairs: Iterable[Tuple[int, int]]) -> List[Tuple[int, int]]:
    """Keep only pairs whose two people are both in `ids`."""
    present = set(ids)
    return [(a, b) for a, b in pairs if a in present and b in present]
