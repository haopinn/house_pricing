"""Draw aggregate residual distributions for the frozen paired test sample."""
import json
import math
from pathlib import Path
import sys

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.ticker import FixedLocator, MaxNLocator, PercentFormatter
import numpy as np

from research.national_resale_backtest import MODELS, load_snapshot, predict_rows


def main(snapshot: Path, output: Path) -> None:
    if output.exists() or output.is_symlink():
        raise FileExistsError("Choose a new output path.")
    frame, lineage = load_snapshot(snapshot)
    published = json.loads((snapshot / "metrics.json").read_text())
    assert published["snapshot"] == lineage
    reference = published["thresholds"]["5"]["overall"]
    records = predict_rows(frame)
    paired = [r for r in records if all(r[key] is not None for key in MODELS)]
    assert len(paired) == reference["common_n"] == 10473

    styles = (
        ("extra_trees", "Extra Trees（含座標）", "#0B766D"),
        ("kriging", "全臺 Ridge＋局部 Kriging", "#6351A0"),
    )
    errors = {key: np.array([r["actual"] - r[key] for r in paired]) / 10000 for key, _, _ in styles}
    absolute = {key: np.sort(np.abs(values)) for key, values in errors.items()}
    summary = {}
    for key, values in absolute.items():
        assert np.all(np.isfinite(values))
        assert math.isclose(values.mean() * 10000, reference["models"][key]["common_mae"], abs_tol=1e-7)
        summary[key] = {
            "mae_ntd_per_ping": float(values.mean() * 10000),
            "absolute_p50_ntd_per_ping": float(np.quantile(values, 0.5) * 10000),
            "absolute_p90_ntd_per_ping": float(np.quantile(values, 0.9) * 10000),
            "median_signed_ntd_per_ping": float(np.median(errors[key]) * 10000),
        }

    # Use the same axes for the two methods. The bin denominator remains the full sample.
    limit = 5 * math.ceil(max(np.quantile(values, 0.99) for values in absolute.values()) / 5)
    bins = np.linspace(-limit, limit, 73)
    rates = {key: np.histogram(values, bins)[0] / len(values) for key, values in errors.items()}
    top_max = max(values.max() for values in rates.values()) * 1.10
    tail = {key: float((values > limit).mean()) for key, values in absolute.items()}
    y = np.arange(1, len(paired) + 1) / len(paired)
    plt.rcParams.update({
        "font.family": ["Noto Sans CJK TC", "DejaVu Sans"],
        "font.size": 12,
        "axes.spines.top": False,
        "axes.spines.right": False,
        "axes.edgecolor": "#A8B6C2",
        "axes.labelcolor": "#26374A",
        "text.color": "#13283F",
        "xtick.color": "#46586B",
        "ytick.color": "#46586B",
        "savefig.facecolor": "#F8FAFC",
    })
    fig, axes = plt.subplots(2, 2, figsize=(10.8, 7.4), facecolor="#F8FAFC")
    fig.subplots_adjust(left=.105, right=.966, top=.805, bottom=.181, wspace=.23, hspace=.60)
    fig.text(.105, .963, "全臺成屋估價｜兩種模型的殘差分布", fontsize=22, fontweight="bold", va="top")
    fig.text(.105, .903, f"2023 時序回測 · 同一批 {len(paired):,} 筆成交 · 單位為萬元／坪",
             fontsize=12.2, color="#46586B", va="top")

    for col, (key, label, color) in enumerate(styles):
        hist, cdf = axes[:, col]
        values = absolute[key]
        mae = float(values.mean())
        for ax in (hist, cdf):
            ax.set_facecolor("#FFFFFF")
            ax.tick_params(length=3, color="#A8B6C2", pad=5)
            ax.grid(axis="y", color="#E2E8F0", linewidth=.8, zorder=0)
            ax.xaxis.set_major_locator(MaxNLocator(nbins=6, integer=True))
        hist.set_title(label, color=color, fontsize=15, loc="left", fontweight="bold", pad=12)
        hist.stairs(rates[key], bins, fill=True, color=color, alpha=.82, linewidth=.4, zorder=2)
        hist.axvline(0, color="#172D41", linewidth=1, linestyle="--", zorder=3)
        hist.set(xlim=(-limit, limit), ylim=(0, top_max), xlabel="有號殘差（成交價 − 預測價）")
        hist.yaxis.set_major_locator(MaxNLocator(nbins=4))
        hist.yaxis.set_major_formatter(PercentFormatter(1, decimals=0))
        if col == 0:
            hist.set_ylabel("各區間占比")

        cdf.step(np.r_[0, values], np.r_[0, y], where="post", color=color, linewidth=2.6, zorder=2)
        cdf.fill_between(np.r_[0, values], np.r_[0, y], step="post", color=color, alpha=.10, zorder=1)
        cdf.axvline(mae, color=color, linewidth=1.25, linestyle=(0, (4, 3)), zorder=3)
        cdf.text(mae + limit * .045, .22, f"MAE {mae:.2f}", color=color, fontsize=11.3,
                 fontweight="bold", bbox={"facecolor": "white", "edgecolor": "none", "pad": 3})
        cdf.set(xlim=(0, limit), ylim=(0, 1.02), xlabel="絕對誤差")
        cdf.yaxis.set_major_locator(FixedLocator([0, .25, .50, .75, 1]))
        cdf.yaxis.set_major_formatter(PercentFormatter(1, decimals=0))
        if col == 0:
            cdf.set_ylabel("累積占比")

    fig.text(.105, .059, "殘差為正表示低估，為負表示高估。MAE 為絕對誤差的平均。",
             fontsize=10.3, color="#46586B")
    fig.text(.105, .031,
             f"橫軸顯示至 ±{limit} 萬元／坪。圖外占比為 Extra Trees {tail['extra_trees']:.2%}、"
             f"Ridge＋Kriging {tail['kriging']:.2%}，均納入 MAE。",
             fontsize=9.7, color="#46586B")
    with output.open("xb") as handle:
        fig.savefig(handle, format="png", dpi=180)
    plt.close(fig)
    print(json.dumps({"n": len(paired), "display_limit_wan": limit, "by_model": summary}, ensure_ascii=False))


if __name__ == "__main__":
    main(*map(Path, sys.argv[1:]))
