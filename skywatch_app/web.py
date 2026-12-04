"""Local launcher and Tailscale Serve dashboard for the shared Sky Watch service."""

import asyncio
import json
import logging
import os
import re
import secrets
import socket
import tempfile
import threading
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

from . import (alert_worker, allsky, calibration, capture, capture_web, equipment, horizons, imaging,
               morning, observatory, service, target_detail, weather_alerts, web_advisory, web_models,
               web_push, weekly)
from .scheduler import DailyScheduler, already_reported, daily_schedule
from .web_store import SiteStore, validate_profile


API = "/api/v1"
ASSETS = Path(__file__).with_name("web_assets")
MAX_BODY_BYTES = 256 * 1024
HOSTED_ORIGIN = re.compile(
    r"https://([a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*)(?::([0-9]{1,5}))?/?",
    re.ASCII | re.IGNORECASE,
)
LOGGER = logging.getLogger(__name__)
ASSESSMENT_FIELDS = (
    "outdoor_call", "explanation", "ensemble_rain_pct", "best_weather_window",
    "weather_windows", "target_windows", "exposure_flags", "radar_clear",
    "rain_verification", "hourly", "darkness", "weather_models", "bedtime_comparison",
)


def report_view(run_id, snapshot, markdown, *, url, chart_available):
    config = snapshot["config"]
    assessment = snapshot.get("assessment")
    if not isinstance(assessment, dict):
        assessment = {}
    visible = {field: assessment[field] for field in ASSESSMENT_FIELDS if field in assessment}
    visible["equipment_evidence"] = equipment.from_snapshot(snapshot)
    return {
        "id": run_id,
        "mode": snapshot["mode"],
        "night": snapshot["night"],
        "generated_utc": snapshot["generated_utc"],
        "location": config["location"],
        "timezone": config["timezone"],
        "exposure": snapshot.get("exposure"),
        "assessment": visible,
        "markdown": markdown,
        "chart_url": f"{url}/chart" if chart_available else None,
        "report_url": f"{url}/report",
    }


@dataclass
class ForecastJob:
    id: str
    site_id: str
    mode: str
    selected_target: imaging.Target | None = None
    status: str = "queued"
    error: str | None = None
    report: dict | None = None
    week: dict | None = None
    calendar: bytes | None = None

    def view(self):
        return {
            "id": self.id, "mode": self.mode, "status": self.status,
            "error": self.error, "report": self.report, "week": self.week,
        }


class DailyReportExpired(Exception):
    """The scheduled forecast can no longer run for its intended local date."""


class ForecastInProgress(Exception):
    """A different target forecast is already running for the site."""


class Dashboard:
    def __init__(self, store, clock, provider):
        self.store = store
        self.clock = clock
        self.provider = provider
        self.jobs = {}
        self.lock = threading.Lock()
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="skywatch-forecast")
        self.demo_lock = threading.Lock()
        self.demo_directory = tempfile.TemporaryDirectory(prefix="skywatch-demo-")
        self.demo_result = None

    def close(self):
        self.worker.shutdown(wait=True, cancel_futures=True)
        self.demo_directory.cleanup()

    def demo(self):
        with self.demo_lock:
            if self.demo_result is None:
                self.demo_result = service.run_demo(output_dir=Path(self.demo_directory.name))
            return self.demo_result

    def start(self, site_id, options, *, scheduled_for=None):
        config = validate_profile(self.store.profile(site_id))
        archive = self.store.archive(site_id)
        mode = options.get("mode")
        checks = options.get("checks", "pending")
        can_retrieve = options.get("can_retrieve", False)
        if mode not in ("report", "bedtime", "week"):
            raise ValueError("Choose a tonight, bedtime, or seven-night forecast.")
        if checks not in ("pending", "clear", "unsafe") or type(can_retrieve) is not bool:
            raise ValueError("Invalid bedtime checks or retrieval availability.")
        if mode != "bedtime" and (checks != "pending" or can_retrieve):
            raise ValueError("Manual checks and retrieval availability apply to bedtime only.")
        target_options = {key: options[key] for key in ("name", "coordinates") if key in options}
        if target_options and mode != "week":
            raise ValueError("Target-only forecasts are available on Week.")
        selected_target = imaging.single_target(**target_options) if target_options else None
        with self.lock:
            for job in self.jobs.values():
                if job.site_id == site_id and job.status in ("queued", "running"):
                    if job.mode == mode == "week" and job.selected_target != selected_target:
                        raise ForecastInProgress
                    return job.view()
            if scheduled_for is not None:
                night, due = scheduled_for
                now = (self.clock or service.utc_now)()
                if now < due or daily_schedule(config, now) != scheduled_for:
                    return None
                if already_reported(self.store, site_id, night, due, now):
                    return None
            if len(self.jobs) >= 32:
                finished = next((key for key, job in self.jobs.items()
                                 if job.status in ("complete", "failed")), None)
                if finished is None:
                    raise ValueError("The forecast queue is full. Try again after a run finishes.")
                del self.jobs[finished]
            job = ForecastJob(secrets.token_hex(12), site_id, mode, selected_target)
            self.jobs[job.id] = job
            self.worker.submit(self.run, job, config, archive, checks, can_retrieve, scheduled_for)
            if scheduled_for is not None:
                LOGGER.info("Queued daily forecast for %s on %s", site_id, night)
            return job.view()

    def run(self, job, config, archive, checks, can_retrieve, scheduled_for=None):
        with self.lock:
            job.status = "running"
        try:
            if job.mode == "week":
                result = service.run_week(config, now=self.clock() if self.clock else None, provider=self.provider,
                                          selected_target=job.selected_target)
                calendar_url = f"{API}/sites/{job.site_id}/jobs/{job.id}/calendar"
                week = {"rows": result.rows, "markdown": result.markdown, "calendar_url": calendar_url}
                if job.selected_target:
                    week["selected_target"] = job.selected_target.label
                with self.lock:
                    job.week = week
                    job.calendar = result.calendar
                    job.status = "complete"
                return
            provider = self.provider
            if scheduled_for is not None:
                def provider(config, exposure, bedtime, now):
                    if now < scheduled_for[1] or daily_schedule(config, now) != scheduled_for:
                        raise DailyReportExpired
                    return (self.provider or service.get_data)(config, exposure, bedtime, now)
            result = service.run_report(config, archive, mode=job.mode, checks=checks, can_retrieve=can_retrieve,
                                        clock=self.clock, provider=provider)
            url = f"{API}/sites/{job.site_id}/runs/{result.name}"
            report = report_view(result.name, result.snapshot, result.markdown, url=url,
                                 chart_available=result.chart_path is not None and result.chart_path.is_file())
            with self.lock:
                job.report = report
                job.status = "complete"
        except DailyReportExpired:
            with self.lock:
                job.error = "The scheduled forecast expired while waiting to run."
                job.status = "failed"
        except Exception:
            if scheduled_for is None:
                LOGGER.exception("Sky Watch %s forecast failed", job.mode)
            with self.lock:
                job.error = "The forecast could not finish. Retry the run or reopen a completed report."
                job.status = "failed"

    def job(self, site_id, job_id, *, calendar=False):
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None or job.site_id != site_id:
                raise KeyError(job_id)
            if calendar:
                if job.calendar is None:
                    raise KeyError(job_id)
                return job.calendar
            return job.view()


def hosted_settings(origin, users):
    match = HOSTED_ORIGIN.fullmatch(origin or "")
    if match is None:
        raise ValueError("Set --origin or SKYWATCH_ORIGIN to the HTTPS Tailscale Serve origin.")
    hostname, port = match.groups()
    if port is not None and not 1 <= int(port) <= 65535:
        raise ValueError("The HTTPS origin port must be between 1 and 65535.")
    authority = hostname.lower()
    if port is not None and int(port) != 443:
        authority += f":{int(port)}"
    if isinstance(users, str):
        users = [user.strip() for user in users.split(",")]
    allowlist = frozenset(users)
    if not allowlist or any(not re.fullmatch(r"[!-~]+", user) or "," in user or user == "*" for user in allowlist):
        raise ValueError("Set --tailscale-users or SKYWATCH_TAILSCALE_USERS to explicit Tailscale login names.")
    return f"https://{authority}", authority, allowlist


def create_app(*, origin, profiles_dir, data_dir, token=None, tailscale_users=None,
               initial_profile=None, clock=None, provider=None):
    """Build the dashboard with a local launcher session or a Tailscale identity allowlist."""
    try:
        from fastapi import FastAPI, Request
        from fastapi.responses import FileResponse, JSONResponse, Response
        from fastapi.staticfiles import StaticFiles
    except ModuleNotFoundError as exc:
        raise ValueError("Install the web extra to use the dashboard, for example pip install '.[web]'.") from exc

    hosted = tailscale_users is not None
    if hosted:
        if token is not None:
            raise ValueError("Choose either a local dashboard session or Tailscale Serve.")
        origin, host, allowed_users = hosted_settings(origin, tailscale_users)
    else:
        if not token:
            raise ValueError("The local dashboard requires a launcher session.")
        host = origin.removeprefix("http://")
        authorization = f"Bearer {token}".encode()
    store = SiteStore(profiles_dir, data_dir, initial_profile)
    push = web_push.PushDelivery(store.data_dir, origin) if hosted else None
    push_enabled = push is not None and push.available()

    @asynccontextmanager
    async def lifespan(app):
        app.state.dashboard = Dashboard(store, clock, provider)
        background_tasks = []
        stop_background = asyncio.Event()
        if hosted:
            app.state.daily_scheduler = DailyScheduler(app.state.dashboard, clock=clock)
            background_tasks.append(asyncio.create_task(app.state.daily_scheduler.run(stop_background)))
        if push_enabled:
            worker = alert_worker.WeatherAlertWorker(store, origin, clock=clock)
            background_tasks.append(asyncio.create_task(worker.run(stop_background)))
        try:
            yield
        finally:
            try:
                stop_background.set()
                await asyncio.gather(*background_tasks)
            finally:
                await asyncio.to_thread(app.state.dashboard.close)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None,
                  redirect_slashes=not hosted, telemetry={"tracing": False, "metrics": False, "logs": False})
    advisory_slots = threading.BoundedSemaphore(2)
    app.mount("/assets", StaticFiles(directory=ASSETS), name="assets")

    @app.middleware("http")
    async def dashboard_requests(request, call_next):
        path = request.scope["path"]
        is_api = path.startswith(API + "/")
        request_origin = request.headers.get("origin")
        if hosted:
            hosts = request.headers.getlist("host")
            origins = request.headers.getlist("origin")
            logins = request.headers.getlist("tailscale-user-login")
            if request.method == "GET" and path == "/healthz":
                response = Response("ok\n", media_type="text/plain")
            elif hosts != [host] or (origins and origins != [origin]):
                response = JSONResponse({"detail": "Use the configured Sky Watch HTTPS address."}, status_code=403)
            elif len(logins) != 1 or logins[0] not in allowed_users:
                response = JSONResponse({"detail": "This dashboard requires an allowed Tailscale login."}, status_code=403)
            elif request.method not in ("GET", "HEAD", "OPTIONS") and origins != [origin]:
                response = JSONResponse({"detail": "This change must come from the Sky Watch dashboard."}, status_code=403)
            else:
                response = await call_next(request)
        elif request.headers.get("host") != host or request_origin not in (None, origin):
            response = JSONResponse({"detail": "This address is limited to the local Sky Watch session."}, status_code=403)
        elif is_api and not secrets.compare_digest(
                request.headers.get("authorization", "").encode(), authorization):
            response = JSONResponse({"detail": "Open the Sky Watch link printed by the launcher."}, status_code=401)
        elif is_api and request.method in ("POST", "PUT") and request_origin != origin:
            response = JSONResponse({"detail": "This change must come from the local dashboard."}, status_code=403)
        else:
            response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
            "img-src 'self' blob: data:; worker-src 'self'; manifest-src 'self'; "
            "base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
        )
        return response

    @app.exception_handler(ValueError)
    async def invalid_input(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=422)

    @app.exception_handler(KeyError)
    async def not_found(request, exc):
        return JSONResponse({"detail": "The site, run, or export is unavailable."}, status_code=404)

    @app.exception_handler(FileExistsError)
    async def profile_exists(request, exc):
        return JSONResponse({"detail": "A profile already uses this site ID."}, status_code=409)

    @app.exception_handler(ForecastInProgress)
    async def forecast_in_progress(request, exc):
        return JSONResponse({"detail": "A week forecast for another target is already running."}, status_code=409)

    @app.exception_handler(capture_web.RequestConflict)
    async def capture_conflict(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    async def json_body(request):
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            raise ValueError("Send a JSON object.")
        body = bytearray()
        async for part in request.stream():
            if len(body) + len(part) > MAX_BODY_BYTES:
                raise ValueError("The upload exceeds 256 KiB.")
            body.extend(part)
        try:
            data = json.loads(body.decode("utf-8-sig"))
            json.dumps(data, allow_nan=False)
        except (ValueError, RecursionError) as exc:
            raise ValueError("Send a valid UTF-8 JSON object with finite numbers.") from exc
        if not isinstance(data, dict):
            raise ValueError("Send a JSON object.")
        return data

    @app.get("/")
    def index():
        return FileResponse(ASSETS / "index.html", media_type="text/html")

    @app.get("/skywatch-worker.js")
    def skywatch_worker():
        if not push_enabled:
            raise KeyError("push")
        return FileResponse(ASSETS / "push-worker.js", media_type="application/javascript")

    @app.get(f"{API}/demo")
    def demo(request: Request):
        result = request.app.state.dashboard.demo()
        return report_view(result.name, result.snapshot, result.markdown, url=f"{API}/demo",
                           chart_available=result.chart_path is not None)

    @app.get(f"{API}/demo/chart")
    def demo_chart(request: Request):
        result = request.app.state.dashboard.demo()
        return FileResponse(result.chart_path, media_type="image/png")

    @app.get(f"{API}/demo/targets/{{target_index}}")
    def demo_target(target_index: int, request: Request):
        return target_detail.describe(request.app.state.dashboard.demo().snapshot, target_index)

    @app.get(f"{API}/demo/target-search")
    def demo_target_search(request: Request, name: str | None = None, coordinates: str | None = None):
        return target_detail.search(request.app.state.dashboard.demo().snapshot, name=name, coordinates=coordinates)

    @app.get(f"{API}/demo/report")
    def demo_report(request: Request):
        directory = request.app.state.dashboard.demo_directory
        request.app.state.dashboard.demo()
        return FileResponse(Path(directory.name) / "report.md", media_type="text/markdown", filename="skywatch-demo.md")

    @app.get(f"{API}/sites")
    def sites():
        return {"sites": store.profiles()}

    @app.get(f"{API}/sites/{{site_id}}")
    def site(site_id: str):
        return {"profile": store.profile(site_id)}

    @app.post(f"{API}/sites", status_code=201)
    async def create_site(request: Request):
        profile = await json_body(request)
        return {"profile": await asyncio.to_thread(store.save, profile)}

    @app.put(f"{API}/sites/{{site_id}}")
    async def edit_site(site_id: str, request: Request):
        profile = await json_body(request)
        return {"profile": await asyncio.to_thread(store.save, profile, site_id=site_id)}

    @app.post(f"{API}/horizon")
    async def parse_horizon(request: Request):
        data = await json_body(request)
        text = data.get("text")
        if not isinstance(text, str):
            raise ValueError("Choose a UTF-8 .hrz skyline file.")
        return {"skyline": horizons.parse_hrz(text.removeprefix("\ufeff"))}

    @app.post(f"{API}/horizon/preview")
    async def preview_horizon(request: Request):
        profile = await json_body(request)
        config = validate_profile(profile)

        def render():
            with tempfile.TemporaryDirectory(prefix="skywatch-horizon-") as directory:
                path = Path(directory) / "skyline.svg"
                with service.chart_lock:
                    horizons.render_preview(config, path)
                return path.read_bytes()

        return Response(await asyncio.to_thread(render), media_type="image/svg+xml")

    @app.get(f"{API}/sites/{{site_id}}/horizon")
    def export_horizon(site_id: str):
        config = validate_profile(store.profile(site_id))
        skyline = horizons.format_hrz(imaging.skyline_samples(config))
        return Response(skyline, media_type="text/plain", headers={
            "Content-Disposition": f'attachment; filename="{site_id}.hrz"',
        })

    @app.post(f"{API}/sites/{{site_id}}/jobs", status_code=202)
    async def start_job(site_id: str, request: Request):
        options = await json_body(request)
        return await asyncio.to_thread(request.app.state.dashboard.start, site_id, options)

    @app.get(f"{API}/sites/{{site_id}}/jobs/{{job_id}}")
    def job_status(site_id: str, job_id: str, request: Request):
        return request.app.state.dashboard.job(site_id, job_id)

    @app.get(f"{API}/sites/{{site_id}}/jobs/{{job_id}}/calendar")
    def calendar(site_id: str, job_id: str, request: Request, reminder: int | None = None):
        data = request.app.state.dashboard.job(site_id, job_id, calendar=True)
        return Response(weekly.calendar_reminder(data, reminder), media_type="text/calendar", headers={
            "Content-Disposition": "attachment; filename=skywatch-week.ics",
        })

    @app.get(f"{API}/sites/{{site_id}}/runs")
    def runs(site_id: str):
        return {"runs": store.runs(site_id)}

    @app.get(f"{API}/sites/{{site_id}}/review")
    def review(site_id: str, night: str | None = None):
        return morning.review_site(store, site_id, night=night, now=(clock or service.utc_now)())

    @app.get(f"{API}/sites/{{site_id}}/cloud-skill")
    def cloud_skill(site_id: str, night: str | None = None, days: int = 30):
        if not 1 <= days <= 90:
            raise ValueError("days must be between 1 and 90")
        config, archive, _, end_night, _ = morning.site_context(store, site_id, night, (clock or service.utc_now)())
        for observing_night in calibration.archive_nights(end_night, days):
            morning.checked_archive(archive, observing_night, include_nearby=True, include_observations=True)
        return calibration.analyze(archive, end_night, days, config)

    @app.get(f"{API}/sites/{{site_id}}/capture-progress")
    def capture_progress(site_id: str, night: str | None = None):
        _, archive, _, end_night, _ = morning.site_context(store, site_id, night, (clock or service.utc_now)())
        return {
            "through": end_night.isoformat(),
            "rows": capture.progress(archive, through=end_night),
            "fits_import": capture_web.fits_available(),
        }

    @app.post(f"{API}/sites/{{site_id}}/capture-goals")
    async def save_capture_goal(site_id: str, request: Request):
        store.profile(site_id)
        payload = await json_body(request)
        return await asyncio.to_thread(capture_web.save_goal, store.archive(site_id), payload)

    @app.post(f"{API}/sites/{{site_id}}/capture-frames")
    async def add_capture_frames(site_id: str, request: Request):
        config = validate_profile(store.profile(site_id))
        payload = await json_body(request)
        today = (clock or service.utc_now)().astimezone(ZoneInfo(config["timezone"])).date()
        return await asyncio.to_thread(capture_web.log_frames, store.archive(site_id), payload, today=today)

    async def import_capture(site_id, request, ingest):
        config = validate_profile(store.profile(site_id))
        payload = await json_body(request)
        zone = ZoneInfo(config["timezone"])
        today = (clock or service.utc_now)().astimezone(zone).date()
        return await asyncio.to_thread(ingest, store.archive(site_id), payload, zone=zone, today=today)

    @app.post(f"{API}/sites/{{site_id}}/capture-fits")
    async def import_capture_fits(site_id: str, request: Request):
        return await import_capture(site_id, request, capture_web.import_fits_headers)

    @app.post(f"{API}/sites/{{site_id}}/capture-xisf")
    async def import_capture_xisf(site_id: str, request: Request):
        return await import_capture(site_id, request, capture_web.import_xisf_metadata)

    @app.get(f"{API}/sites/{{site_id}}/observatory")
    def observatory_status(site_id: str):
        store.profile(site_id)
        return observatory.evaluate(store.archive(site_id), site_id, now=clock() if clock else None)

    def alerts_for(site_id):
        store.profile(site_id)
        return weather_alerts.AlertStore(store.archive(site_id), site_id, clock=clock)

    @app.get(f"{API}/sites/{{site_id}}/weather-alerts")
    def weather_alert_status(site_id: str):
        return alerts_for(site_id).status() | {"available": push_enabled}

    @app.post(f"{API}/push-key")
    def weather_push_key():
        if not push_enabled:
            raise ValueError("Phone alerts require HTTPS hosting and the push extra.")
        return {"public_key": push.public_key(create=True)}

    @app.post(f"{API}/sites/{{site_id}}/weather-alerts")
    async def weather_alert_arm(site_id: str, request: Request):
        if not push_enabled:
            raise ValueError("Phone alerts require HTTPS hosting and the push extra.")
        alerts = alerts_for(site_id)
        payload = await json_body(request)
        if set(payload) != {"run_id", "subscription"} or not isinstance(payload["run_id"], str):
            raise ValueError("Choose a saved forecast and subscribe this device.")
        run_id = payload["run_id"]
        def arm():
            saved, _, _ = store.run(site_id, run_id)
            subscription = web_push.validate_subscription(payload["subscription"])
            return alerts.arm(run_id, saved, subscription=subscription) | {"available": True}
        return await asyncio.to_thread(arm)

    @app.post(f"{API}/sites/{{site_id}}/weather-alerts/stop")
    def weather_alert_stop(site_id: str):
        alerts = alerts_for(site_id)
        alerts.disarm()
        return alerts.status() | {"available": push_enabled}

    @app.get(f"{API}/sites/{{site_id}}/allsky")
    def allsky_frame(site_id: str):
        store.profile(site_id)
        frame = allsky.latest(store.archive(site_id), site_id, now=clock() if clock else None)
        if frame:
            frame["image_url"] = f"{API}/sites/{site_id}/allsky/{frame['frame_id']}"
        return {"frame": frame}

    @app.get(f"{API}/sites/{{site_id}}/allsky/{{frame_id}}")
    def allsky_image(site_id: str, frame_id: str):
        store.profile(site_id)
        data = allsky.image(store.archive(site_id), site_id, frame_id)
        if data is None:
            raise KeyError(frame_id)
        return Response(data, media_type="image/jpeg")

    @app.post(f"{API}/sites/{{site_id}}/observe")
    async def observe(site_id: str, request: Request):
        payload = await json_body(request)
        return await asyncio.to_thread(morning.observe_site, store, site_id, payload, now=(clock or service.utc_now)())

    @app.get(f"{API}/sites/{{site_id}}/runs/{{run_id}}")
    def run(site_id: str, run_id: str):
        snapshot, markdown, chart_available = store.run(site_id, run_id)
        return report_view(run_id, snapshot, markdown, url=f"{API}/sites/{site_id}/runs/{run_id}",
                           chart_available=chart_available)

    @app.get(f"{API}/sites/{{site_id}}/runs/{{run_id}}/report")
    def report_file(site_id: str, run_id: str):
        path = store.artifact(site_id, run_id, "md")
        return FileResponse(path, media_type="text/markdown", filename=path.name)

    @app.get(f"{API}/sites/{{site_id}}/runs/{{run_id}}/targets/{{target_index}}")
    def run_target(site_id: str, run_id: str, target_index: int):
        snapshot, _, _ = store.run(site_id, run_id)
        return target_detail.describe(snapshot, target_index)

    @app.get(f"{API}/sites/{{site_id}}/runs/{{run_id}}/target-search")
    def run_target_search(site_id: str, run_id: str, name: str | None = None, coordinates: str | None = None):
        snapshot, _, _ = store.run(site_id, run_id)
        return target_detail.search(snapshot, name=name, coordinates=coordinates)

    def run_advisory(site_id, run_id, describe, **options):
        if not advisory_slots.acquire(blocking=False):
            return JSONResponse({"detail": "Two advisory checks are already running. Try again shortly."}, status_code=429)
        try:
            snapshot, _, _ = store.run(site_id, run_id)
            return describe(snapshot, store.archive(site_id), now=clock() if clock else None, **options)
        finally:
            advisory_slots.release()

    @app.post(f"{API}/sites/{{site_id}}/runs/{{run_id}}/sky-quality")
    def sky_quality(site_id: str, run_id: str):
        return run_advisory(site_id, run_id, web_advisory.describe)

    @app.post(f"{API}/sites/{{site_id}}/runs/{{run_id}}/targets/{{target_index}}/directional-cloud")
    def directional_cloud(site_id: str, run_id: str, target_index: int):
        return run_advisory(site_id, run_id, web_advisory.describe, target_index=target_index)

    @app.post(f"{API}/sites/{{site_id}}/runs/{{run_id}}/cloud-models")
    def cloud_models(site_id: str, run_id: str):
        return run_advisory(site_id, run_id, web_models.describe)

    @app.get(f"{API}/sites/{{site_id}}/runs/{{run_id}}/capture-plan")
    def capture_plan(site_id: str, run_id: str):
        snapshot, _, _ = store.run(site_id, run_id)
        plan, csv_text = capture.draft_plan(store.archive(site_id), snapshot, now=(clock or service.utc_now)(),
                                            config=service.validate_profile(store.profile(site_id)))
        return {**plan, "run_id": run_id, "csv": csv_text}

    @app.get(f"{API}/sites/{{site_id}}/runs/{{run_id}}/chart")
    def chart_file(site_id: str, run_id: str):
        return FileResponse(store.artifact(site_id, run_id, "png"), media_type="image/png")

    return app


def dashboard_paths(args, source_dir):
    config_dir = service.user_directory("XDG_CONFIG_HOME", ".config")
    profile_path = args.site or config_dir / "site.json"
    initial_profile = None
    if args.site or profile_path.is_file():
        initial_profile = json.loads(profile_path.read_text(encoding="utf-8-sig"))
        service.validate_profile(initial_profile, source_dir=source_dir)
    profiles_dir = args.profiles_dir or config_dir / "profiles"
    data_dir = args.data_dir or service.user_directory("XDG_DATA_HOME", ".local/share")
    return {"profiles_dir": profiles_dir, "data_dir": data_dir, "initial_profile": initial_profile}


def launch(args, *, source_dir=None):
    try:
        import uvicorn
    except ModuleNotFoundError as exc:
        raise ValueError("Install the web extra to use the dashboard, for example pip install '.[web]'.") from exc
    paths = dashboard_paths(args, source_dir)
    token = secrets.token_urlsafe(32)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        app = create_app(origin=origin, token=token, **paths)
        url = f"{origin}/#session={token}"
        print(f"Open Sky Watch at {url}", flush=True)
        if not args.no_browser:
            threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
        config = uvicorn.Config(app, host="127.0.0.1", access_log=False, proxy_headers=False)
        uvicorn.Server(config).run(sockets=[listener])


def serve(args, *, source_dir=None):
    try:
        import uvicorn
    except ModuleNotFoundError as exc:
        raise ValueError("Install the web extra to use the dashboard, for example pip install '.[web]'.") from exc
    if not 1 <= args.port <= 65535:
        raise ValueError("--port must be between 1 and 65535")
    origin = args.origin if args.origin is not None else os.environ.get("SKYWATCH_ORIGIN", "")
    users = args.tailscale_users if args.tailscale_users is not None else os.environ.get("SKYWATCH_TAILSCALE_USERS", "")
    app = create_app(origin=origin, tailscale_users=users, **dashboard_paths(args, source_dir))
    # Serve checks caller identity. Keep this listener behind that trusted proxy.
    uvicorn.run(app, host=args.bind, port=args.port, access_log=False, proxy_headers=False, server_header=False)
