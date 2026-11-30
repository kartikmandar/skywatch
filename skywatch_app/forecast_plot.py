"""Render the hourly forecast table as a static chart."""

from zoneinfo import ZoneInfo

from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from matplotlib.ticker import MaxNLocator

from .sources import forecast_models, uses_local_weather

INK = "#172c46"
MUTED = "#526580"
GRID = "#d9e2ee"
DARKNESS = "#eef3fa"
THRESHOLD = "#a0444e"
COLORS = ("#1769aa", "#b45115", "#008270", "#7c4ba1", "#5e6c31")
STYLES = ("-", "--", "-.", ":", (0, (5, 2, 1, 2)))


def series(ax, times, values, label, index):
    ax.plot(times, values, label=label, color=COLORS[index], linestyle=STYLES[index],
            linewidth=1.9, marker="o", markersize=3, markeredgewidth=0, zorder=4)


def threshold(ax, value, label):
    ax.axhline(value, color=THRESHOLD, linestyle=(0, (3, 3)), linewidth=1.15,
               label=label, zorder=3)


def render_forecast(path, subtitle, exposure, darkness, hours, estimates, config, *, partial_ends=()):
    ends, rows = zip(*hours)
    start = exposure[0]
    times = [(end - start).total_seconds() / 3600 for end in ends]
    zone = ZoneInfo(config["timezone"])
    local_ends = [end.astimezone(zone) for end in ends]
    abbreviations = {end.tzname() for end in local_ends}
    tick_format = "%H:%M" if len(abbreviations) == 1 else "%H:%M %Z"
    tick_step = max(1, (len(times) + 12) // 13)
    tick_indices = sorted(set(range(0, len(times), tick_step))
                          | {index for index, end in enumerate(ends) if end in partial_ends})

    figure = Figure(figsize=(10.4, 9.0), facecolor="#f5f8fc")
    FigureCanvasAgg(figure)
    axes = figure.subplots(5, sharex=True)
    figure.subplots_adjust(left=.115, right=.80, top=.865, bottom=.108, hspace=.74)
    title = "Catania Sky Watch" if uses_local_weather(config) else "Sky Watch"
    figure.text(.05, .955, title, color=INK, fontsize=27, fontweight="bold")
    figure.text(.052, .918, subtitle, color=MUTED, fontsize=11)
    note = "Blue shading marks astronomical darkness. Missing samples leave gaps."
    if partial_ends:
        note += "  * Partial exposure. Forecast values use the full hourly bucket."
    figure.text(.052, .023, note, color=MUTED, fontsize=9)
    before = max(start, darkness.start) if darkness else start
    after = min(exposure[1], darkness.end) if darkness else start
    captions = (
        (f"Hourly chance of ≥{config['ensemble_wet_hour_mm']:g} mm precipitation", "% of members"),
        ("Hourly precipitation by model", "mm"),
        ("Median cloud cover across models", "% cover"),
        ("Median relative humidity", "% humidity"),
        ("Median air temperature above dew point", "°C"),
    )
    for ax, (title, unit) in zip(axes, captions):
        ax.set_facecolor("white")
        ax.set_title(title, loc="left", color=INK, fontsize=11, fontweight="bold", pad=7)
        ax.set_ylabel(unit, color=MUTED, fontsize=8.5)
        ax.set_axisbelow(True)
        ax.grid(color=GRID, linewidth=.6)
        ax.spines[:].set_visible(False)
        ax.tick_params(axis="both", length=0, pad=5, colors=MUTED, labelsize=8.5)
        ax.yaxis.set_major_locator(MaxNLocator(nbins=4))
        if before < after:
            ax.axvspan((before - start).total_seconds() / 3600,
                       (after - start).total_seconds() / 3600, color=DARKNESS, zorder=0)

    rain_chance, amounts, clouds, humidity, dew = axes
    for index, (name, (_, hourly)) in enumerate(estimates.items()):
        series(rain_chance, times, hourly, name, index)
    limit = config["rain_probability_max_pct"]
    threshold(rain_chance, limit, f"{limit:g}% limit")
    rain_chance.set_ylim(-4, 104)
    rain_chance.set_yticks((0, 25, 50, 75, 100))

    for index, (key, (name, _)) in enumerate(forecast_models(config).items()):
        series(amounts, times, [row["rain"].get(key) for row in rows], name, index)
    veto = config["single_model_veto_mm"]
    threshold(amounts, veto, f"{veto:g} mm single-model veto")
    amounts.set_ylim(bottom=-.03)

    for index, layer in enumerate(("total", "low", "mid", "high")):
        series(clouds, times, [row["clouds"][layer] for row in rows], layer.title(), index)
    clouds.set_ylim(-4, 104)
    clouds.set_yticks((0, 25, 50, 75, 100))

    lower, upper = config["humidity_min_pct"], config["humidity_max_pct"]
    series(humidity, times, [row["humidity"] for row in rows], "Model median", 0)
    humidity.axhspan(lower, upper, color="#dceee7", alpha=.7, zorder=1,
                     label=f"{lower:g}–{upper:g}% range")
    humidity.set_ylim(0, 104)
    humidity.set_yticks((0, 25, 50, 75, 100))

    series(dew, times, [row["dew_spread"] for row in rows], "Model median", 0)
    spread = config["dew_spread_min_c"]
    threshold(dew, spread, f"{spread:g} °C minimum")

    for ax in axes:
        ax.legend(loc="upper left", bbox_to_anchor=(1.015, 1.08), fontsize=8,
                  labelcolor=INK, frameon=False, handlelength=2.4, borderaxespad=0)
    dew.set_xticks([times[index] for index in tick_indices],
                   [local_ends[index].strftime(tick_format) + ("*" if ends[index] in partial_ends else "")
                    for index in tick_indices])
    if len(abbreviations) > 1:
        dew.tick_params(axis="x", labelrotation=35)
    dew.set_xlim(0, times[-1] + .16)
    time_label = f"Hour ending ({next(iter(abbreviations))})" if len(abbreviations) == 1 else "Local hour ending"
    dew.set_xlabel(time_label, color=MUTED, fontsize=9, labelpad=7)
    figure.savefig(path, dpi=155, bbox_inches="tight", pad_inches=.24)
