"""Plot the aligned main windows after ai_study."""

import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as md
import matplotlib.pyplot as plt
import matplotlib.ticker as mt
import pandas as pd
from matplotlib.font_manager import FontProperties


def plot(root, out):
    font = FontProperties(fname="C:/Windows/Fonts/msyh.ttc", size=10)
    bold = FontProperties(fname="C:/Windows/Fonts/msyhbd.ttc", size=16)
    fig, axes = plt.subplots(1, 2, figsize=(14, 5.5), dpi=145)
    fig.subplots_adjust(top=0.71, bottom=0.17, left=0.061, right=0.982, wspace=0.16)
    fig.text(
        0.03,
        0.9,
        "AI 科技主线   /   扣费后累计收益与中证人工智能主题指数",
        fontproperties=bold,
        color="#142e47",
    )
    for ax, year, title in zip(
        axes,
        ["2026", "2023"],
        ["2026 年至 12 月 11 日", "2023–2025 年连续账户"],
        strict=True,
    ):
        x = pd.read_csv(root / year / "curves.csv", index_col=0, parse_dates=True)
        for key, name, color in [
            ("ai", "中证人工智能", "#91a2b4"),
            ("dual", "原双滤", "#334360"),
            ("rotation", "产业链轮动", "#ce762b"),
            ("state", "加市场状态", "#735db0"),
            ("full", "完整策略", "#008775"),
        ]:
            s = x[key] / x[key].iloc[0] - 1
            ax.plot(s, color=color, lw=1.9 if key == "full" else 1.24, label=name)
            ax.scatter(s.index[-1], s.iloc[-1], s=14, color=color)
        ax.set_title(title, loc="left", fontproperties=font, color="#142e47", pad=9)
        ax.axhline(0, lw=0.75, color="#91a2b4")
        ax.set_xlim(x.index[0], x.index[-1])
        ax.xaxis.set_major_locator(
            md.MonthLocator(bymonth=[1, 3, 5, 7, 9, 11] if year == "2026" else [1, 7])
        )
        ax.xaxis.set_major_formatter(
            md.DateFormatter("%m" if year == "2026" else "%Y.%m")
        )
        ax.yaxis.set_major_formatter(mt.PercentFormatter(1, decimals=0))
        ax.spines[:].set_visible(False)
        ax.grid(axis="y", color="#dbe4ed", lw=0.6)
        ax.tick_params(length=0, colors="#3b5368")
    fig.legend(
        *axes[0].get_legend_handles_labels(),
        loc="lower left",
        bbox_to_anchor=(0.024, 0.785),
        ncol=5,
        frameon=False,
        prop=font,
    )
    fig.text(
        0.033,
        0.045,
        "两图纵轴刻度不同。各段以此前最后一个交易日为起点。紫线包含趋势选股和市场状态过滤，绿线再加入波动率预算与仓位上限。",
        fontproperties=font,
        color="#425c71",
    )
    fig.savefig(out)


if __name__ == "__main__":
    plot(Path(sys.argv[1]), sys.argv[2])
