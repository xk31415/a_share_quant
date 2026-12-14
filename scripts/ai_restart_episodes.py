"""Count consecutive flat targets, including idle periods without eligible stocks."""

from pathlib import Path
import sys
import pandas as pd


def episodes(p):
    dates = pd.read_csv(p / "state.csv", parse_dates=["date"]).date
    log = pd.read_csv(p / "band/signals.csv", parse_dates=["trade_date"])
    flat = log[log.kind.eq("flat")].set_index("trade_date").reason.reindex(dates)
    active = flat.notna()
    candidates = flat.index.isin(log[log.kind.eq("watch")].trade_date)
    blocks = active.ne(active.shift()).cumsum()
    rows = []
    for _, group in flat[active].groupby(blocks):
        rows.append(
            [
                group.index[0],
                group.index[-1],
                len(group),
                group.eq("circuit_breaker").sum(),
                int(candidates[flat.index.isin(group.index)].sum()),
            ]
        )
    df = pd.DataFrame(
        rows, columns=["start", "end", "sessions", "triggers", "with_candidates"]
    )
    df.to_csv(p / "episodes.csv", index=False)
    print(
        p,
        df.sessions.sum(),
        len(df),
        df.sessions.max(),
        df.triggers.sum(),
        df.with_candidates.sum(),
    )


if __name__ == "__main__":
    for p in Path(sys.argv[1]).rglob("state.csv"):
        if "circuit" not in p.parts and (p.parent / "band/signals.csv").exists():
            episodes(p.parent)
