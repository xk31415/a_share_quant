"""Daily technology indices built from point-in-time equity baskets."""

import numpy as np
import pandas as pd


def _series(values: pd.Series, name: str) -> pd.Series:
    if (
        not isinstance(values, pd.Series)
        or not values.index.is_unique
        or values.index.hasnans
        or values.dtype.kind in "bc"
    ):
        raise ValueError(f"invalid {name} series or duplicate symbols")
    return values.astype(float)


class Basket:
    """Chain gross close-to-close returns using the preceding close's weights.

    Each call represents one trading session in chronological order. Supply all
    adjusted closes, including exits, and the eligible symbols' positive 20-day
    mean trading values. A missing prior member is marked at its last valid
    close. A new member must have a valid initial price.
    """

    def __init__(self):
        self.levels = dict(equal=1.0, amount=1.0, core=1.0)
        self._prices = pd.Series(dtype=float)
        self._weights = np.empty(0)

    def step(self, close: pd.Series, liquidity: pd.Series) -> dict:
        quotes = _series(close, "close")
        amounts = _series(liquidity, "liquidity")
        if amounts.empty or not np.isfinite(amounts).all() or (amounts <= 0).any():
            raise ValueError("empty basket or invalid trading values")
        if np.isinf(quotes).any() or (quotes <= 0).any():
            raise ValueError("invalid adjusted close")

        # A stable value sort retains the ascending symbol order within ties.
        ranked = amounts.sort_index().sort_values(ascending=False, kind="stable")
        prices = quotes.reindex(ranked.index).fillna(self._prices)
        if prices.isna().any():
            raise ValueError("missing initial price for new member")
        scaled = ranked.to_numpy() / ranked.iloc[0]
        weights = scaled / scaled.sum()

        previous = self._prices
        levels = self.levels.copy()
        missing = 0
        if not previous.empty:
            marks = quotes.reindex(previous.index)
            missing = int(marks.isna().sum())
            returns = marks.fillna(previous).to_numpy() / previous.to_numpy() - 1
            levels["equal"] *= 1 + float(returns.mean())
            levels["amount"] *= 1 + float(returns @ self._weights)
            levels["core"] *= 1 + float(returns[:50].mean())
            if not all(np.isfinite(v) and v > 0 for v in levels.values()):
                raise ValueError("invalid technology index level")

        # Commit all three indices and the next return's weights together.
        self._prices, self._weights, self.levels = prices, weights, levels
        return {**levels, "n": len(ranked), "missing": missing}
