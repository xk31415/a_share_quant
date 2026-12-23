"""Point-in-time selection for the core technology basket experiments."""

import numpy as np
import pandas as pd


def _symbols(names):
    return all(isinstance(s, str) and s and s == s.strip() for s in names)


def _validate(members, groups):
    if not members or not _symbols(members) or len(set(members)) != len(members):
        raise ValueError("expected unique nonempty symbols")
    if not isinstance(groups, dict) or not groups or not _symbols(groups):
        raise ValueError("missing or invalid chain names")
    if any(
        not isinstance(g, (set, frozenset)) or not _symbols(g) for g in groups.values()
    ):
        raise ValueError("invalid chain membership")
    if set(members).difference(set().union(*groups.values())):
        raise ValueError("unclassified stock in eligible basket")


class Selection:
    """Call once per trading close, in order, with a new instance per account."""

    def __init__(self):
        self._prior = frozenset()

    def step(
        self, liquidity: pd.Series, groups: dict[str, set[str]]
    ) -> dict[str, list[str]]:
        if not isinstance(liquidity, pd.Series) or liquidity.dtype.kind not in "iuf":
            raise ValueError("expected numeric trading values")
        _validate(liquidity.index.tolist(), groups)
        amounts = liquidity.astype(float)
        if not np.isfinite(amounts).all() or (amounts <= 0).any():
            raise ValueError("trading values must be positive and finite")
        ranked = (
            amounts.sort_index()
            .sort_values(ascending=False, kind="stable")
            .index.tolist()
        )
        core = ranked[:50]
        retained = [s for s in ranked[:60] if s in self._prior]
        keep = set(retained)
        buffer = retained + [s for s in core if s not in keep][: 50 - len(retained)]

        # Each queue is ordered by today's rank. Skip any stock a prior chain took.
        queues = [iter([s for s in ranked if s in groups[g]]) for g in sorted(groups)]
        balanced = []
        used = set()
        while len(balanced) < len(core):
            for queue in queues:
                for s in queue:
                    if s not in used:
                        used.add(s)
                        balanced.append(s)
                        break
                if len(balanced) == len(core):
                    break
        self._prior = frozenset(buffer)
        return {"core": core, "buffer": buffer, "balanced": balanced}


def exposures(members: list[str], groups: dict[str, set[str]]) -> dict[str, float]:
    """Split each equally weighted member's share across its current chains."""
    _validate(members, groups)
    result = dict.fromkeys(sorted(groups), 0.0)
    for s in members:
        matched = [g for g in result if s in groups[g]]
        share = 1.0 / (len(members) * len(matched))
        for g in matched:
            result[g] += share
    return result
