"""Print a deterministic Sydney report from synthetic weather without a network request."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from . import cli, history, planning, sources


SYDNEY_NOW = datetime(2026, 8, 12, 7, tzinfo=UTC)
SYDNEY_PROFILE = Path(__file__).with_name("examples") / "sydney.json"


def clear_forecast(exposure, now, models):
    ends = list(planning.hour_ends(*exposure))
    timestamps = [int(end.timestamp()) for end in ends]
    values = dict.fromkeys(sources.FIELDS, 0)
    values.update(temperature_2m=16, dew_point_2m=10, relative_humidity_2m=60, wind_gusts_10m=10)
    hourly = {"time": timestamps}
    for model in models:
        hourly.update({f"{field}_{model}": [value] * len(ends) for field, value in values.items()})
    data = {"models": hourly}
    for model, (_, count) in sources.ENSEMBLES.items():
        data[model] = {"time": timestamps, "precipitation": [0] * len(ends)}
        data[model].update({f"precipitation_member{index:02d}": [0] * len(ends) for index in range(1, count)})
    for model in (*models, *sources.ENSEMBLES):
        data[f"run:{model}"] = {"initialized": int((now - timedelta(hours=1)).timestamp()), "cycle": 21_600}
    return data


def main(output_dir=None):
    args = SimpleNamespace(
        mode="report", site=SYDNEY_PROFILE,
        retrieve=None, rain_limit=None, checks="pending", can_retrieve=False,
    )
    config = cli.load_config(args)
    night, exposure = planning.exposure_window(SYDNEY_NOW, config, bedtime=False)
    data = clear_forecast(exposure, SYDNEY_NOW, sources.forecast_models(config))
    chart = None
    if output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)
        chart = output_dir / "forecast.png"
    report, _ = cli.make_report(args, config, night, exposure, SYDNEY_NOW, data, {},
                                chart_path=chart, synthetic=True)
    report = "**Offline demo using synthetic weather.**\n\n" + report
    if output_dir is not None:
        history.atomic_write(output_dir / "report.md", report)
    print(report, end="")


if __name__ == "__main__":
    main()
