import json
import unittest
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from skywatch_app import planning
from skywatch_app import providers
from skywatch_app import sources


class ProviderPresetTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 30, 13, tzinfo=UTC)
        self.exposure = (self.now, self.now + timedelta(hours=3))
        self.global_site = {"provider_preset": "global", "latitude": -33.87, "longitude": 151.21}

    def test_global_queries_only_the_configured_deterministic_models_in_utc(self):
        end = self.now + timedelta(hours=1)
        stamps = [int(end.timestamp())]
        fields = {f"{field}_{key}": [1] for key in sources.GLOBAL_MODELS for field in sources.FIELDS}
        with patch("skywatch_app.sources.get_json", return_value={"hourly": {"time": stamps, **fields}}) as get_json:
            raw = sources.forecast(self.global_site, self.exposure)
        query = parse_qs(urlsplit(get_json.call_args.args[0]).query)
        expected = ["ecmwf_ifs", "ncep_gfs_global", "ukmo_global_deterministic_10km"]
        self.assertEqual(query["models"], [",".join(expected)])
        self.assertEqual(query["timezone"], ["GMT"])
        samples, = planning.sample_models(raw, [end], self.global_site)
        self.assertEqual(list(samples), expected)
        self.assertEqual(samples["ncep_gfs_global"]["precipitation"], 1)

    def test_global_bedtime_skips_local_requests_and_keeps_other_feeds_on_failure(self):
        with (
            patch("skywatch_app.sources.forecast", side_effect=OSError),
            patch("skywatch_app.sources.ensemble", return_value={}) as ensemble,
            patch("skywatch_app.sources.model_run", return_value={}) as metadata,
            patch("skywatch_app.radar.radar_status") as radar,
            patch("skywatch_app.sources.sicily_bulletin") as bulletin,
            patch("skywatch_app.sources.etna_notice") as etna,
            patch("skywatch_app.observations.metars") as metars,
            patch("skywatch_app.satellite.collect") as satellite,
        ):
            data, errors = providers.get_data(self.global_site, self.exposure, True, self.now)

        for regional in (radar, bulletin, etna, metars, satellite):
            regional.assert_not_called()
        self.assertEqual(errors, {"models": "OSError"})
        self.assertEqual({call.args[2] for call in ensemble.call_args_list}, set(sources.ENSEMBLES))
        self.assertEqual(
            {call.args[0] for call in metadata.call_args_list},
            {domain for _, domain in sources.GLOBAL_MODELS.values()} | sources.ENSEMBLES.keys(),
        )
        self.assertEqual(
            set(data),
            {f"run:{key}" for key in sources.GLOBAL_MODELS | sources.ENSEMBLES} | sources.ENSEMBLES.keys(),
        )

    def test_age_issues_distinguish_missing_and_stale_for_enabled_models(self):
        data = {f"run:{key}": {"initialized": self.now.timestamp(), "cycle": 21600}
                for key in sources.GLOBAL_MODELS | sources.ENSEMBLES}
        self.assertEqual(providers.forecast_age_issues(data, self.now, self.global_site), [])
        data.pop("run:ecmwf_ifs")
        data["run:ncep_gfs_global"]["initialized"] -= 15 * 3600
        self.assertEqual(
            providers.forecast_age_issues(data, self.now, self.global_site),
            ["ECMWF IFS run time unavailable", "NOAA GFS forecast run stale or invalid"],
        )

    def test_invalid_provider_metadata_is_rejected_before_rendering(self):
        epoch = self.now.timestamp()
        valid = {
            "last_run_initialisation_time": epoch,
            "last_run_availability_time": epoch,
            "update_interval_seconds": 21600,
        }
        with patch("skywatch_app.sources.get_json", return_value=valid):
            self.assertEqual(sources.model_run("ecmwf_ifs")["initialized"], epoch)
        for invalid in (None, "today", float("inf"), 1e20):
            with self.subTest(value=invalid), patch("skywatch_app.sources.get_json", return_value={
                **valid, "last_run_initialisation_time": invalid,
            }), self.assertRaises(ValueError):
                sources.model_run("ecmwf_ifs")

    def test_global_partial_deterministic_data_does_not_pass_hourly_checks(self):
        config = json.loads(Path(__file__).with_name("config.json").read_text()) | self.global_site
        config["cloud_agreement_min_models"] = 2
        end = self.now + timedelta(hours=1)
        fields = {f"{field}_{key}": [0] for key in sources.GLOBAL_MODELS for field in sources.FIELDS}
        fields["precipitation_ncep_gfs_global"] = None
        samples, = planning.sample_models({"time": [int(end.timestamp())], **fields}, [end], config)
        metrics = planning.summarize_hour(samples, [0, 0], config)
        self.assertIn("forecast data incomplete", metrics["reasons"])

    def test_catania_metadata_switch_uses_utc_date(self):
        midnight = datetime(2026, 11, 30, tzinfo=UTC)
        local_zone = timezone(timedelta(hours=1))
        for stamp, expected in (
            (midnight - timedelta(seconds=1), "dwd_icon_eu"),
            (midnight, "dwd_icon_eu_native"),
        ):
            with (
                self.subTest(expected=expected),
                patch("skywatch_app.sources.forecast"), patch("skywatch_app.sources.ensemble"),
                patch("skywatch_app.sources.model_run") as metadata,
                patch("skywatch_app.sources.sicily_bulletin"), patch("skywatch_app.sources.etna_notice"),
                patch("skywatch_app.radar.radar_status"),
            ):
                providers.get_data({}, self.exposure, False, stamp.astimezone(local_zone))
                self.assertEqual([call.args[0] for call in metadata.call_args_list
                                  if call.args[0].startswith("dwd_icon_eu")], [expected])


if __name__ == "__main__":
    unittest.main()
