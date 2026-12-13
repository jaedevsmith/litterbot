"""litterbot: local Litter-Robot 4 history + dashboard."""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from . import analytics, db, health, reporter
from .config import env
from .mqtt_bridge import MqttBridge
from .poller import Poller

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("litterbot")

ENABLE_CONTROLS = os.environ.get("ENABLE_CONTROLS", "true").lower() == "true"
CONTROL_TOKEN = env("CONTROL_TOKEN")  # optional extra lock on the buttons
DISABLE_POLLER = os.environ.get("DISABLE_POLLER", "false").lower() == "true"  # for testing

STATIC = Path(__file__).parent / "static"
poller = Poller()
mqtt = MqttBridge()


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init()
    os.makedirs(analytics.PHOTO_DIR, exist_ok=True)
    tasks = []
    if not DISABLE_POLLER:
        poller.hooks.append(health.evaluate)
        if mqtt.enabled:
            mqtt.start()
            poller.hooks.append(mqtt.publish)
        tasks.append(asyncio.create_task(poller.run_forever()))
        tasks.append(asyncio.create_task(scheduler()))
    yield
    for t in tasks:
        t.cancel()
        try:
            await t
        except asyncio.CancelledError:
            pass
    await poller.close()
    mqtt.stop()


async def scheduler():
    """Every 5 min: weekly report check."""
    while True:
        try:
            await reporter.maybe_run()
        except Exception:
            log.exception("scheduler tick failed")
        await asyncio.sleep(300)


def _check_token(x_token: str) -> None:
    if CONTROL_TOKEN and x_token != CONTROL_TOKEN:
        raise HTTPException(401, "Bad or missing X-Token")


app = FastAPI(title="litterbot", lifespan=lifespan)


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return FileResponse(STATIC / "favicon.ico", media_type="image/x-icon")


@app.get("/apple-touch-icon.png", include_in_schema=False)
@app.get("/apple-touch-icon-precomposed.png", include_in_schema=False)
def touch_icon():
    return FileResponse(STATIC / "apple-touch-icon.png", media_type="image/png")


@app.get("/site.webmanifest", include_in_schema=False)
def manifest():
    return FileResponse(STATIC / "site.webmanifest", media_type="application/manifest+json")


@app.get("/healthz")
def healthz():
    return {
        "ok": poller.last_error is None,
        "last_poll": poller.last_poll or db.get_meta("last_poll"),
        "error": poller.last_error,
    }


@app.get("/api/status")
def api_status():
    s = analytics.status()
    s["error"] = poller.last_error
    s["controls"] = ENABLE_CONTROLS
    s["control_token_required"] = bool(CONTROL_TOKEN)
    return s


@app.get("/api/pets")
def api_pets():
    return analytics.pets_summary()


@app.get("/api/weights")
def api_weights(days: int = 90):
    return analytics.weights(days)


@app.get("/api/visits/daily")
def api_visits(days: int = 30):
    return analytics.visits_daily(days)


@app.get("/api/visits/hourly")
def api_hourly(days: int = 30):
    return analytics.hourly_heatmap(days)


@app.get("/api/cycles/daily")
def api_cycles(days: int = 30):
    return analytics.cycles_daily(days)


@app.get("/api/levels")
def api_levels(hours: int = 168):
    return analytics.levels(hours)


@app.get("/api/activity")
def api_activity(limit: int = 100):
    return analytics.activity(min(limit, 1000))


@app.get("/api/summary")
def api_summary():
    """Flat JSON for Home Assistant rest sensors."""
    return analytics.summary()


@app.post("/api/refresh")
async def api_refresh():
    if DISABLE_POLLER or poller.account is None:
        raise HTTPException(503, "Poller not connected")
    await poller.poll_once()
    return {"ok": True}


@app.post("/api/cmd/{cmd}")
async def api_cmd(cmd: str, x_token: str = Header(default="")):
    if not ENABLE_CONTROLS:
        raise HTTPException(403, "Controls disabled (ENABLE_CONTROLS=false)")
    _check_token(x_token)
    if cmd not in {"clean", "reset", "nightlight_on", "nightlight_off"}:
        raise HTTPException(404, "Unknown command")
    try:
        ok = await poller.command(cmd)
    except RuntimeError as e:
        raise HTTPException(503, str(e))
    return {"ok": ok, "cmd": cmd}


# ---------------- health
@app.get("/api/alerts")
def api_alerts():
    return {"active": health.active_alerts(), "history": health.alert_history(90)}


@app.post("/api/alerts/{alert_id}/dismiss")
def api_dismiss(alert_id: int):
    health.dismiss(alert_id)
    return {"ok": True}


@app.get("/api/faults")
def api_faults(days: int = 90):
    return analytics.faults(days)


@app.get("/api/vet-report")
def api_vet_report(days: int = 90):
    return analytics.vet_report(days)


@app.get("/report")
def report_page():
    return FileResponse(STATIC / "report.html")


# ---------------- weekly LLM report
@app.get("/api/reports")
def api_reports(limit: int = 12):
    return reporter.list_reports(limit)


@app.post("/api/reports/generate")
async def api_generate_report(x_token: str = Header(default="")):
    _check_token(x_token)
    return await reporter.generate(push=False)


# ---------------- cat photos
MAX_PHOTO_BYTES = 15 * 1024 * 1024


@app.post("/api/pets/{pet_id}/photo")
async def api_upload_photo(pet_id: str, file: UploadFile = File(...), x_token: str = Header(default="")):
    _check_token(x_token)
    if pet_id not in analytics.pet_names():
        raise HTTPException(404, "Unknown pet")
    raw = await file.read(MAX_PHOTO_BYTES + 1)
    if len(raw) > MAX_PHOTO_BYTES:
        raise HTTPException(413, "Photo too big (15 MB max)")
    from io import BytesIO

    from PIL import Image, ImageOps

    try:
        img = Image.open(BytesIO(raw))
        img = ImageOps.exif_transpose(img).convert("RGB")
    except Exception:
        raise HTTPException(400, "Not an image I can read")
    img = ImageOps.fit(img, (256, 256), Image.Resampling.LANCZOS)  # center-crop square thumbnail
    path = analytics.photo_path(pet_id)
    img.save(path, "JPEG", quality=85)
    return {"ok": True}


@app.get("/api/pets/{pet_id}/photo")
def api_get_photo(pet_id: str):
    path = analytics.photo_path(pet_id)
    if not os.path.exists(path):
        raise HTTPException(404, "No photo")
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "no-cache"})


@app.delete("/api/pets/{pet_id}/photo")
def api_delete_photo(pet_id: str, x_token: str = Header(default="")):
    _check_token(x_token)
    path = analytics.photo_path(pet_id)
    if os.path.exists(path):
        os.remove(path)
    return Response(status_code=204)


app.mount("/static", StaticFiles(directory=STATIC), name="static")
