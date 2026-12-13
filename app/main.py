"""litterbot: local Litter-Robot 4 history + dashboard."""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import analytics, db
from .mqtt_bridge import MqttBridge
from .poller import Poller

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("litterbot")

ENABLE_CONTROLS = os.environ.get("ENABLE_CONTROLS", "true").lower() == "true"
CONTROL_TOKEN = os.environ.get("CONTROL_TOKEN", "")  # optional extra lock on the buttons
DISABLE_POLLER = os.environ.get("DISABLE_POLLER", "false").lower() == "true"  # for testing

STATIC = Path(__file__).parent / "static"
poller = Poller()
mqtt = MqttBridge()


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init()
    task = None
    if not DISABLE_POLLER:
        if mqtt.enabled:
            mqtt.start()
            poller.on_update = mqtt.publish
        task = asyncio.create_task(poller.run_forever())
    yield
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    await poller.close()
    mqtt.stop()


app = FastAPI(title="litterbot", lifespan=lifespan)


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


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
    if CONTROL_TOKEN and x_token != CONTROL_TOKEN:
        raise HTTPException(401, "Bad or missing X-Token")
    if cmd not in {"clean", "reset", "nightlight_on", "nightlight_off"}:
        raise HTTPException(404, "Unknown command")
    try:
        ok = await poller.command(cmd)
    except RuntimeError as e:
        raise HTTPException(503, str(e))
    return {"ok": ok, "cmd": cmd}


app.mount("/static", StaticFiles(directory=STATIC), name="static")
