"""Background poller: pulls Litter-Robot 4 + pet data from Whisker's cloud into SQLite."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone

from pylitterbot import Account
from pylitterbot.exceptions import LitterRobotLoginException
from pylitterbot.enums import LitterBoxStatus
from pylitterbot.robot.litterrobot4 import LitterRobot4

from . import db
from .config import env

log = logging.getLogger("litterbot.poller")

USERNAME = env("WHISKER_USERNAME") or None
PASSWORD = env("WHISKER_PASSWORD") or None
TOKEN_PATH = os.environ.get("TOKEN_PATH", "/data/token.json")

POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "300"))       # robot status + activity
PET_POLL_SECONDS = int(os.environ.get("PET_POLL_SECONDS", "1800"))  # pet profiles + weight history
BACKFILL_DAYS = int(os.environ.get("BACKFILL_DAYS", "30"))

# Weigh-in filtering / cat matching
MIN_VALID_LBS = float(os.environ.get("MIN_VALID_LBS", "3.0"))    # SmartScale's own minimum
MAX_VALID_LBS = float(os.environ.get("MAX_VALID_LBS", "30.0"))
MATCH_TOLERANCE_LBS = float(os.environ.get("MATCH_TOLERANCE_LBS", "1.5"))

WEIGHT_RE = re.compile(r"([\d.]+)\s*lbs", re.I)


def _action_text(action) -> str:
    return action.text if isinstance(action, LitterBoxStatus) else str(action)


def _save_token(token: dict | None) -> None:
    if not token:
        return
    try:
        os.makedirs(os.path.dirname(TOKEN_PATH), exist_ok=True)
        tmp = TOKEN_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(token, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, TOKEN_PATH)
    except OSError as e:
        log.warning("Couldn't save token: %s", e)


def _load_token() -> dict | None:
    try:
        with open(TOKEN_PATH) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


class Poller:
    def __init__(self) -> None:
        self.account: Account | None = None
        self.last_error: str | None = None
        self.last_poll: str | None = None
        self.last_pet_poll: datetime | None = None
        self._lock = asyncio.Lock()
        self.hooks: list = []  # async callables run after every successful poll

    # ---------- connection ----------
    async def connect(self) -> None:
        if not (USERNAME and PASSWORD) and not _load_token():
            raise RuntimeError("Set WHISKER_USERNAME and WHISKER_PASSWORD in .env")
        self.account = Account(token=_load_token(), token_update_callback=_save_token)
        await self.account.connect(
            username=USERNAME,
            password=PASSWORD,
            load_robots=True,
            load_pets=True,
            robot_types=[LitterRobot4],
        )
        log.info(
            "Connected: %d robot(s), %d pet(s)",
            len(self.account.robots),
            len(self.account.pets),
        )

    async def close(self) -> None:
        if self.account:
            await self.account.disconnect()

    @property
    def robots(self) -> list[LitterRobot4]:
        if not self.account:
            return []
        return [r for r in self.account.robots if isinstance(r, LitterRobot4)]

    def robot(self, serial: str | None = None) -> LitterRobot4 | None:
        for r in self.robots:
            if serial is None or r.serial == serial:
                return r
        return None

    # ---------- main loop ----------
    async def run_forever(self) -> None:
        backoff = 30
        while True:
            try:
                if self.account is None:
                    await self.connect()
                await self.poll_once()
                self.last_error = None
                backoff = 30
                await asyncio.sleep(POLL_SECONDS)
            except asyncio.CancelledError:
                raise
            except LitterRobotLoginException as e:
                self.last_error = f"Whisker login failed: {e} Check WHISKER_USERNAME/WHISKER_PASSWORD in .env (wrap the password in single quotes if it has $ or #)."
                log.error(self.last_error)
                self.account = None
                try:
                    os.remove(TOKEN_PATH)  # stale token can cause this too
                except OSError:
                    pass
                await asyncio.sleep(900)  # bad creds: don't hammer Whisker
            except Exception as e:  # keep the loop alive no matter what Whisker does
                self.last_error = f"{type(e).__name__}: {e}"
                log.exception("Poll failed, retrying in %ss", backoff)
                # Force a fresh login next time if the session looks dead
                try:
                    await self.close()
                except Exception:
                    pass
                self.account = None
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 1800)

    async def poll_once(self) -> None:
        async with self._lock:
            now = datetime.now(timezone.utc)
            for robot in self.robots:
                await robot.refresh()
                self._store_robot(robot)
                self._store_snapshot(robot)
                await self._store_activity(robot)

            if self.last_pet_poll is None or (now - self.last_pet_poll).total_seconds() >= PET_POLL_SECONDS:
                await self._store_pets()
                self.last_pet_poll = now

            self.last_poll = db.utcnow()
            db.set_meta("last_poll", self.last_poll)
        for hook in self.hooks:
            try:
                await hook()
            except Exception:
                log.exception("post-poll hook %s failed", getattr(hook, "__name__", hook))

    # ---------- storage ----------
    def _store_robot(self, r: LitterRobot4) -> None:
        with db.db() as c:
            c.execute(
                "INSERT INTO robots(serial,name,model,firmware,updated_at,wait_minutes) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(serial) DO UPDATE SET name=excluded.name, model=excluded.model, "
                "firmware=excluded.firmware, updated_at=excluded.updated_at, wait_minutes=excluded.wait_minutes",
                (r.serial, r.name, r.model, r.firmware, db.utcnow(), r.clean_cycle_wait_time_minutes),
            )

    def _store_snapshot(self, r: LitterRobot4) -> None:
        with db.db() as c:
            c.execute(
                """INSERT INTO snapshots(ts,serial,status_code,status_text,is_online,is_sleeping,
                   litter_level,waste_drawer_level,drawer_full,cycle_count,pet_weight,night_light)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    db.utcnow(),
                    r.serial,
                    r.status_code,
                    r.status_text,
                    int(bool(r.is_online)),
                    int(bool(r.is_sleeping)),
                    r.litter_level,
                    r.waste_drawer_level,
                    int(bool(r.is_waste_drawer_full)),
                    r.cycle_count,
                    r.pet_weight,
                    int(bool(r.night_light_mode_enabled)),
                ),
            )

    async def _store_activity(self, r: LitterRobot4) -> None:
        key = f"activity_cursor:{r.serial}"
        cursor = db.get_meta(key)
        if cursor:
            # overlap an hour so nothing slips through; UNIQUE constraint dedupes
            start = datetime.fromisoformat(cursor) - timedelta(hours=1)
            limit = 500
        else:
            start = datetime.now(timezone.utc) - timedelta(days=BACKFILL_DAYS)
            limit = 5000
            log.info("First run for %s: backfilling %d days of activity", r.serial, BACKFILL_DAYS)

        acts = await r.get_activity_history(limit=limit, start=start)
        newest = cursor
        rows, weigh_ins = [], []
        for a in acts:
            ts = db.to_utc_iso(a.timestamp)
            text = _action_text(a.action)
            rows.append((ts, r.serial, text))
            if text.startswith("Pet Weight Recorded"):
                m = WEIGHT_RE.search(text)
                if m:
                    weigh_ins.append((ts, float(m.group(1))))
            if newest is None or ts > newest:
                newest = ts

        refs = self._pet_reference_weights()
        with db.db() as c:
            c.executemany("INSERT OR IGNORE INTO activity(ts,serial,action) VALUES(?,?,?)", rows)
            for ts, w in weigh_ins:
                valid = MIN_VALID_LBS <= w <= MAX_VALID_LBS
                pet_id = match_pet(w, refs) if valid else None
                c.execute(
                    "INSERT OR IGNORE INTO visits(ts,serial,weight,pet_id,valid) VALUES(?,?,?,?,?)",
                    (ts, r.serial, w, pet_id, int(valid)),
                )
        if newest:
            db.set_meta(key, newest)

    async def _store_pets(self) -> None:
        if not self.account:
            return
        await self.account.load_pets()
        with db.db() as c:
            for p in self.account.pets:
                if p.is_deceased:
                    continue
                try:
                    history = await p.fetch_weight_history(limit=200)
                except Exception as e:
                    log.warning("Weight history for %s failed: %s", p.name, e)
                    history = []
                c.execute(
                    "INSERT INTO pets(id,name,estimated_weight,last_weight,image_url,updated_at) "
                    "VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name, "
                    "estimated_weight=excluded.estimated_weight, last_weight=excluded.last_weight, "
                    "image_url=excluded.image_url, updated_at=excluded.updated_at",
                    (p.id, p.name, p.estimated_weight, p.last_weight_reading, p.image_url, db.utcnow()),
                )
                c.executemany(
                    "INSERT OR IGNORE INTO pet_weights(pet_id,ts,weight) VALUES(?,?,?)",
                    [(p.id, db.to_utc_iso(h.timestamp), h.weight) for h in history],
                )
        self._reassign_unmatched()

    def _pet_reference_weights(self) -> dict[str, float]:
        """Best current weight for each cat: median of their last 10 SmartScale readings."""
        refs: dict[str, float] = {}
        with db.db() as c:
            for p in c.execute("SELECT id, last_weight, estimated_weight FROM pets").fetchall():
                ws = [
                    row["weight"]
                    for row in c.execute(
                        "SELECT weight FROM pet_weights WHERE pet_id=? ORDER BY ts DESC LIMIT 10",
                        (p["id"],),
                    )
                ]
                if ws:
                    ws.sort()
                    refs[p["id"]] = ws[len(ws) // 2]
                elif p["last_weight"] or p["estimated_weight"]:
                    refs[p["id"]] = p["last_weight"] or p["estimated_weight"]
        return refs

    def _reassign_unmatched(self) -> None:
        refs = self._pet_reference_weights()
        if not refs:
            return
        cutoff = (datetime.now(timezone.utc) - timedelta(days=BACKFILL_DAYS + 1)).isoformat()
        with db.db() as c:
            for v in c.execute(
                "SELECT ts, serial, weight FROM visits WHERE valid=1 AND pet_id IS NULL AND ts>=?",
                (cutoff,),
            ).fetchall():
                pid = match_pet(v["weight"], refs)
                if pid:
                    c.execute(
                        "UPDATE visits SET pet_id=? WHERE ts=? AND serial=?",
                        (pid, v["ts"], v["serial"]),
                    )

    # ---------- controls ----------
    async def command(self, cmd: str, serial: str | None = None) -> bool:
        r = self.robot(serial)
        if r is None:
            raise RuntimeError("No robot connected yet")
        if cmd == "clean":
            ok = await r.start_cleaning()
        elif cmd == "reset":
            ok = await r.reset()
        elif cmd == "nightlight_on":
            ok = await r.set_night_light(True)
        elif cmd == "nightlight_off":
            ok = await r.set_night_light(False)
        else:
            raise ValueError(f"Unknown command {cmd}")
        # pick up the new state shortly after
        asyncio.get_running_loop().call_later(15, lambda: asyncio.ensure_future(self.poll_once()))
        return bool(ok)


def match_pet(weight: float, refs: dict[str, float]) -> str | None:
    """Assign a weigh-in to the closest cat, but only if it's clearly that cat."""
    if not refs:
        return None
    ranked = sorted(refs.items(), key=lambda kv: abs(kv[1] - weight))
    best_id, best_w = ranked[0]
    if abs(best_w - weight) > MATCH_TOLERANCE_LBS:
        return None
    if len(ranked) > 1:
        second_gap = abs(ranked[1][1] - weight)
        # two cats about the same weight -> too ambiguous to call
        if second_gap - abs(best_w - weight) < 0.4:
            return None
    return best_id
