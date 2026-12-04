"""Print a deterministic Sydney report from synthetic weather without a network request."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import planning, service, sources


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
    print(service.run_demo(output_dir=output_dir).markdown, end="")


if __name__ == "__main__":
    main()
