"""Paired calendar sensitivity for the two main periods."""

import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd
from matplotlib.font_manager import FontProperties
from matplotlib.ticker import PercentFormatter

from scripts.ai_rotation import NAMES


def plot(main, shift, output):
    font = FontProperties(fname="C:/Windows/Fonts/msyh.ttc", size=10)
    bold = FontProperties(fname="C:/Windows/Fonts/msyhbd.ttc", size=16)
    fig, axes = plt.subplots(2, 2, figsize=(14, 7.8), dpi=140)
    fig.subplots_adjust(
        left=0.12, right=0.97, top=0.79, bottom=0.12, wspace=0.15, hspace=0.52
    )
    fig.text(
        0.038,
        0.925,
        "AI 产业链轮动   /   调仓日期对策略表现的影响",
        fontproperties=bold,
        color="#142e47",
    )
    labels = [
        "原轮动",
        "加市场状态",
        "改选核心龙头",
        "加动态风控",
        "市场状态＋风控",
        "三项组合",
    ]
    for row, y in enumerate(["2026", "2023"]):
        a, b = [
            pd.read_csv(root / y / "comparison.csv", index_col=0).loc[list(NAMES[:-1])]
            for root in [main, shift]
        ]
        for col, k in enumerate(["return", "dd"]):
            ax = axes[row, col]
            for i, (v, w) in enumerate(zip(a[k], b[k], strict=True)):
                ax.plot([v, w], [i, i], c="#bdc9d5", lw=2, zorder=2)
                for j, (val, color) in enumerate([(v, "#126a70"), (w, "#c55e23")]):
                    ax.scatter(
                        val,
                        i,
                        c=color,
                        s=38,
                        edgecolor="white",
                        linewidth=0.75,
                        zorder=3 + j,
                        marker="o" if not j else "D",
                    )
                    left = (v < w) if not j else (v >= w)
                    ax.annotate(
                        f"{val:+.1f}%",
                        (val, i),
                        xytext=(-8 if left else 8, 0),
                        textcoords="offset points",
                        ha="right" if left else "left",
                        va="center",
                        fontsize=9,
                        color=color,
                    )
            ax.set_yticks(
                range(6), labels if not col else [""] * 6, fontproperties=font
            )
            ax.set_ylim(5.6, -0.6)
            ax.margins(x=0.19)
            ax.axvline(0, color="#9aabb9", lw=0.9)
            ax.grid(axis="y", color="#e0e7ed", lw=0.7)
            ax.spines[:].set_visible(False)
            ax.tick_params(length=0, colors="#354a61", pad=7)
            ax.xaxis.set_major_formatter(PercentFormatter(100, decimals=0))
            ax.set_title(
                ("2026 年至 12 月 11 日" if not row else "2023–2025 年")
                + "    "
                + ("累计收益" if not col else "最大回撤"),
                loc="left",
                fontproperties=font,
                pad=10,
                color="#142e47",
            )
    for c, m, label in [
        ("#126a70", "o", "原定调仓日"),
        ("#c55e23", "D", "首次选股推迟两个交易日"),
    ]:
        axes[0, 0].scatter([], [], c=c, marker=m, label=label)
    fig.legend(
        loc="lower left", bbox_to_anchor=(0.03, 0.835), frameon=False, ncol=2, prop=font
    )
    fig.text(
        0.04,
        0.028,
        "各账户按同一区间计算，均含交易费用与滑点。首次选股日期变动后，每五个交易日重选的日期和账户断路路径随之变化。",
        fontproperties=font,
        color="#435971",
    )
    fig.savefig(output)


if __name__ == "__main__":
    plot(*map(Path, sys.argv[1:]))
