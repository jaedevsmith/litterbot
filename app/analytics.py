"""Read-side queries for the dashboard and the HA-friendly summary."""

from __future__ import annotations

import os
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from statistics import mean, median
from zoneinfo import ZoneInfo

from . import db

TZ = ZoneInfo(os.environ.get("TZ") or "UTC")
CLEAN_DONE = "Clean Cycle Complete"


PHOTO_DIR = os.environ.get("PHOTO_DIR", "/data/photos")


def photo_path(pet_id: str) -> str:
    safe = "".join(ch for ch in pet_id if ch.isalnum() or ch in "-_")
    return os.path.join(PHOTO_DIR, f"{safe}.jpg")


def _local_day(ts: str) -> date:
    return datetime.fromisoformat(ts).astimezone(TZ).date()


def _since(days: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")


def _day_range(days: int) -> list[date]:
    today = datetime.now(TZ).date()
    return [today - timedelta(days=i) for i in range(days - 1, -1, -1)]


def _r(x, n=2):
    return None if x is None else round(x, n)


def pet_names() -> dict[str, str]:
    with db.db() as c:
        return {r["id"]: r["name"] for r in c.execute("SELECT id, name FROM pets")}


def status() -> dict:
    with db.db() as c:
        robots = []
        for rb in c.execute("SELECT * FROM robots ORDER BY name"):
            snap = c.execute(
                "SELECT * FROM snapshots WHERE serial=? ORDER BY ts DESC LIMIT 1", (rb["serial"],)
            ).fetchone()
            robots.append({**dict(rb), "latest": dict(snap) if snap else None})
    return {"robots": robots, "last_poll": db.get_meta("last_poll")}


def pets_summary() -> list[dict]:
    out = []
    today = datetime.now(TZ).date()
    with db.db() as c:
        pets = c.execute("SELECT * FROM pets ORDER BY name").fetchall()
        for p in pets:
            w = c.execute(
                "SELECT ts, weight FROM pet_weights WHERE pet_id=? AND ts>=? ORDER BY ts",
                (p["id"], _since(60)),
            ).fetchall()
            recent = [x["weight"] for x in w if x["ts"] >= _since(7)]
            prior = [x["weight"] for x in w if _since(37) <= x["ts"] < _since(23)]
            last30 = [x["weight"] for x in w if x["ts"] >= _since(30)]
            latest = w[-1]["weight"] if w else (p["last_weight"] or p["estimated_weight"])

            visits = c.execute(
                "SELECT ts FROM visits WHERE pet_id=? AND valid=1 AND ts>=? ORDER BY ts",
                (p["id"], _since(8)),
            ).fetchall()
            by_day = defaultdict(int)
            for v in visits:
                by_day[_local_day(v["ts"])] += 1
            last7 = [by_day.get(today - timedelta(days=i), 0) for i in range(1, 8)]

            dur = durations(p["id"], 7)
            avg7 = median(recent) if recent else None
            avgprior = median(prior) if prior else None
            out.append(
                {
                    "id": p["id"],
                    "name": p["name"],
                    "image_url": p["image_url"],
                    "latest_weight": _r(latest),
                    "weight_7d": _r(avg7),
                    "weight_30d": _r(median(last30) if last30 else None),
                    "weight_change_30d": _r(avg7 - avgprior) if (avg7 and avgprior) else None,
                    "weight_change_pct_30d": _r((avg7 - avgprior) / avgprior * 100, 1)
                    if (avg7 and avgprior)
                    else None,
                    "visits_today": by_day.get(today, 0),
                    "visits_per_day_7d": _r(mean(last7), 1),
                    "last_visit": visits[-1]["ts"] if visits else None,
                    "median_visit_s_7d": dur["median_s"],
                    "short_visits_7d": dur["short"],
                    "has_photo": os.path.exists(photo_path(p["id"])),
                }
            )
    return out


def weights(days: int = 90) -> dict:
    names = pet_names()
    series = defaultdict(list)
    with db.db() as c:
        for r in c.execute(
            "SELECT pet_id, ts, weight FROM pet_weights WHERE ts>=? ORDER BY ts", (_since(days),)
        ):
            series[r["pet_id"]].append([r["ts"], r["weight"]])
    return {
        "pets": [
            {"id": pid, "name": names.get(pid, pid), "points": pts} for pid, pts in series.items()
        ]
    }


def visits_daily(days: int = 30) -> dict:
    names = pet_names()
    rng = _day_range(days)
    idx = {d: i for i, d in enumerate(rng)}
    counts = {pid: [0] * days for pid in names}
    unknown = [0] * days
    junk = [0] * days
    with db.db() as c:
        for v in c.execute("SELECT ts, pet_id, valid FROM visits WHERE ts>=?", (_since(days + 1),)):
            i = idx.get(_local_day(v["ts"]))
            if i is None:
                continue
            if not v["valid"]:
                junk[i] += 1
            elif v["pet_id"] in counts:
                counts[v["pet_id"]][i] += 1
            else:
                unknown[i] += 1
    return {
        "days": [d.isoformat() for d in rng],
        "series": [{"name": names[pid], "counts": cs} for pid, cs in counts.items()]
        + [{"name": "Unmatched", "counts": unknown}],
        "junk": junk,
    }


def cycles_daily(days: int = 30) -> dict:
    rng = _day_range(days)
    idx = {d: i for i, d in enumerate(rng)}
    counts = [0] * days
    with db.db() as c:
        for a in c.execute(
            "SELECT ts FROM activity WHERE action=? AND ts>=?", (CLEAN_DONE, _since(days + 1))
        ):
            i = idx.get(_local_day(a["ts"]))
            if i is not None:
                counts[i] += 1
    return {"days": [d.isoformat() for d in rng], "counts": counts}


def levels(hours: int = 168) -> dict:
    with db.db() as c:
        rows = c.execute(
            "SELECT ts, litter_level, waste_drawer_level FROM snapshots WHERE ts>=? ORDER BY ts",
            (_since(hours / 24),),
        ).fetchall()
    return {
        "points": [[r["ts"], r["litter_level"], r["waste_drawer_level"]] for r in rows]
    }


def hourly_heatmap(days: int = 30) -> dict:
    """Valid visits by hour-of-day, per cat — when do they go?"""
    names = pet_names()
    grid = {pid: [0] * 24 for pid in names}
    with db.db() as c:
        for v in c.execute(
            "SELECT ts, pet_id FROM visits WHERE valid=1 AND pet_id IS NOT NULL AND ts>=?",
            (_since(days),),
        ):
            if v["pet_id"] in grid:
                grid[v["pet_id"]][datetime.fromisoformat(v["ts"]).astimezone(TZ).hour] += 1
    return {"pets": [{"name": names[pid], "hours": h} for pid, h in grid.items()]}


def activity(limit: int = 100) -> list[dict]:
    with db.db() as c:
        return [
            dict(r)
            for r in c.execute("SELECT ts, action FROM activity ORDER BY ts DESC LIMIT ?", (limit,))
        ]


def summary() -> dict:
    """Flat key/values — built for Home Assistant `rest` sensors and MQTT."""
    st = status()
    snap = st["robots"][0]["latest"] if st["robots"] and st["robots"][0]["latest"] else {}
    cyc = cycles_daily(8)["counts"]
    out = {
        "last_poll": st["last_poll"],
        "status": snap.get("status_text"),
        "online": bool(snap.get("is_online")) if snap else None,
        "litter_level": snap.get("litter_level"),
        "waste_drawer_level": snap.get("waste_drawer_level"),
        "drawer_full": bool(snap.get("drawer_full")) if snap else None,
        "cycles_today": cyc[-1] if cyc else 0,
        "cycles_per_day_7d": _r(mean(cyc[:-1]), 1) if len(cyc) > 1 else None,
        "pets": {},
    }
    for p in pets_summary():
        key = p["name"].lower().replace(" ", "_")
        hours_since = None
        if p["last_visit"]:
            hours_since = _r(
                (datetime.now(timezone.utc) - datetime.fromisoformat(p["last_visit"])).total_seconds()
                / 3600,
                1,
            )
        out["pets"][key] = {
            "name": p["name"],
            "weight": p["latest_weight"],
            "weight_7d": p["weight_7d"],
            "weight_change_30d": p["weight_change_30d"],
            "visits_today": p["visits_today"],
            "visits_per_day_7d": p["visits_per_day_7d"],
            "hours_since_last_visit": hours_since,
        }
    return out


# ---------------------------------------------------------------- faults
FAULTS = {
    "Cat Sensor Fault", "Cat Sensor Timing", "Cat Sensor Fault At Startup",
    "Dump + Home Position Fault", "Dump Position Fault", "Home Position Fault",
    "Over Torque Fault", "Pinch Detect", "Pinch Detect At Startup",
    "Drawer Full At Startup", "Bonnet Removed", "Offline",
}


def faults(days: int = 90) -> dict:
    """Fault events per day by type, plus totals and the most recent ones."""
    rng = _day_range(days)
    idx = {d: i for i, d in enumerate(rng)}
    by_type: dict[str, list[int]] = {}
    recent = []
    with db.db() as c:
        rows = c.execute(
            f"SELECT ts, action FROM activity WHERE ts>=? AND action IN ({','.join('?' * len(FAULTS))}) ORDER BY ts DESC",
            (_since(days + 1), *FAULTS),
        ).fetchall()
    for r in rows:
        i = idx.get(_local_day(r["ts"]))
        if i is None:
            continue
        by_type.setdefault(r["action"], [0] * days)[i] += 1
        if len(recent) < 25:
            recent.append(dict(r))
    totals = sorted(((k, sum(v)) for k, v in by_type.items()), key=lambda kv: -kv[1])
    return {
        "days": [d.isoformat() for d in rng],
        "series": [{"name": k, "counts": by_type[k]} for k, _ in totals],
        "totals": [{"name": k, "count": n} for k, n in totals],
        "recent": recent,
    }


# ---------------------------------------------------------------- durations
def durations(pet_id: str, days: int = 7) -> dict:
    short_s = float(os.environ.get("SHORT_VISIT_SECONDS", "45"))
    with db.db() as c:
        ds = [
            r["duration_s"]
            for r in c.execute(
                "SELECT duration_s FROM visits WHERE pet_id=? AND valid=1 AND duration_s>=0 AND ts>=?",
                (pet_id, _since(days)),
            )
        ]
    return {
        "median_s": _r(median(ds), 0) if ds else None,
        "short": sum(1 for d in ds if d < short_s),
        "measured": len(ds),
    }


# ---------------------------------------------------------------- vet report
def vet_report(days: int = 90) -> dict:
    names = pet_names()
    today = datetime.now(TZ).date()
    out = {"generated": datetime.now(TZ).strftime("%b %d, %Y %I:%M %p"), "days": days,
           "start": (today - timedelta(days=days)).isoformat(), "end": today.isoformat(), "pets": []}
    vd = visits_daily(days)
    with db.db() as c:
        pets = c.execute("SELECT * FROM pets ORDER BY name").fetchall()
        for p in pets:
            pid = p["id"]
            w = [dict(r) for r in c.execute(
                "SELECT ts, weight FROM pet_weights WHERE pet_id=? AND ts>=? ORDER BY ts", (pid, _since(days)))]
            ws = [x["weight"] for x in w]
            counts = next((s["counts"] for s in vd["series"] if s["name"] == p["name"]), [0] * days)
            hours = [0] * 24
            for v in c.execute("SELECT ts FROM visits WHERE pet_id=? AND valid=1 AND ts>=?", (pid, _since(days))):
                hours[datetime.fromisoformat(v["ts"]).astimezone(TZ).hour] += 1
            # "start" = first 2 weeks of data inside the window (may be shorter than `days` early on)
            first = []
            if w:
                cutoff = (datetime.fromisoformat(w[0]["ts"]) + timedelta(days=14)).isoformat()
                first = [x for x in w if x["ts"] < cutoff]
            last = [x for x in w if x["ts"] >= _since(14)]
            # don't let days before the first recorded visit drag the average down
            lead = next((i for i, n in enumerate(counts) if n), len(counts))
            active_counts = counts[lead:]
            out["pets"].append({
                "id": pid, "name": p["name"],
                "weights": [[x["ts"], x["weight"]] for x in w],
                "weight_min": _r(min(ws)) if ws else None,
                "weight_max": _r(max(ws)) if ws else None,
                "weight_start": _r(median([x["weight"] for x in first])) if first else None,
                "weight_end": _r(median([x["weight"] for x in last])) if last else None,
                "visits_daily": counts,
                "visits_avg": _r(mean(active_counts), 1) if active_counts else None,
                "visits_max": max(counts) if counts else None,
                "hours": hours,
                "duration": durations(pid, days),
            })
    out["visit_days"] = vd["days"]
    from .health import alert_history
    out["alerts"] = alert_history(days)
    return out
