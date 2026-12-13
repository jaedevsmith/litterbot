"""Health checks: visit durations + statistical alerts. No LLM involved — math decides."""

from __future__ import annotations

import logging
import math
import os
from datetime import datetime, timedelta, timezone
from statistics import mean, median, pstdev

from . import db, notify
from .analytics import TZ, pet_names

log = logging.getLogger("litterbot.health")

FREQ_MULT = float(os.environ.get("ALERT_FREQ_MULT", "2.0"))           # 24h visits vs normal daily
FREQ_MIN = int(os.environ.get("ALERT_FREQ_MIN", "5"))                 # never alert below this many
NO_VISIT_HOURS = float(os.environ.get("ALERT_NO_VISIT_HOURS", "18"))
WEIGHT_DROP_PCT = float(os.environ.get("ALERT_WEIGHT_DROP_PCT", "5"))  # vs ~4 weeks ago
SHORT_VISIT_SECONDS = float(os.environ.get("SHORT_VISIT_SECONDS", "45"))
SHORT_MIN = int(os.environ.get("ALERT_SHORT_MIN", "3"))
BASELINE_DAYS = 14
MIN_BASELINE_DAYS = 7

DUMP = "Clean Cycle In Progress"
INTERRUPT = "Cat Sensor Interrupted"
WEIGH = "Pet Weight Recorded"

KIND_LABEL = {
    "frequent_visits": "Frequent visits",
    "no_visit": "No visits",
    "weight_drop": "Weight dropping",
    "short_visits": "Short visits",
}


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------- durations
def compute_durations() -> int:
    """Estimate how long each cat was in the globe.

    Timeline on an LR4: weigh-in -> cat leaves -> wait N min -> 'Clean Cycle In Progress'.
    So time-in-globe ~= (cycle start - weigh-in) - wait. If another cat or a sensor
    interrupt lands in between, the timer reset and we can't tell -> -1 (unknown).
    """
    done = 0
    now = _now()
    with db.db() as c:
        waits = {r["serial"]: (r["wait_minutes"] or 7) for r in c.execute("SELECT serial, wait_minutes FROM robots")}
        pending = c.execute(
            "SELECT ts, serial FROM visits WHERE duration_s IS NULL ORDER BY ts"
        ).fetchall()
        for v in pending:
            t0 = datetime.fromisoformat(v["ts"])
            nxt = c.execute(
                "SELECT ts, action FROM activity WHERE serial=? AND ts>? AND ts<=? "
                "AND (action=? OR action=? OR action LIKE ?) ORDER BY ts LIMIT 1",
                (v["serial"], v["ts"], _iso(t0 + timedelta(minutes=45)), DUMP, INTERRUPT, WEIGH + "%"),
            ).fetchone()
            dur = None
            if nxt and nxt["action"] == DUMP:
                secs = (datetime.fromisoformat(nxt["ts"]) - t0).total_seconds() - waits.get(v["serial"], 7) * 60
                dur = max(0.0, secs) if secs < 1800 else -1
            elif nxt:  # another cat / interrupt got there first
                dur = -1
            elif now - t0 > timedelta(hours=2):  # never saw the cycle
                dur = -1
            if dur is not None:
                c.execute("UPDATE visits SET duration_s=? WHERE ts=? AND serial=?", (dur, v["ts"], v["serial"]))
                done += 1
    return done


# ---------------------------------------------------------------- stats helpers
def daily_counts(pet_id: str, days: int, short_only: bool = False) -> list[int]:
    """Visit counts for the `days` full local days before today (oldest first)."""
    today = datetime.now(TZ).date()
    start_local = datetime.combine(today - timedelta(days=days), datetime.min.time(), TZ)
    end_local = datetime.combine(today, datetime.min.time(), TZ)
    q = "SELECT ts FROM visits WHERE pet_id=? AND valid=1 AND ts>=? AND ts<?"
    args = [pet_id, _iso(start_local.astimezone(timezone.utc)), _iso(end_local.astimezone(timezone.utc))]
    if short_only:
        q += " AND duration_s>=0 AND duration_s<?"
        args.append(SHORT_VISIT_SECONDS)
    counts = {today - timedelta(days=i): 0 for i in range(1, days + 1)}
    with db.db() as c:
        for r in c.execute(q, args):
            d = datetime.fromisoformat(r["ts"]).astimezone(TZ).date()
            if d in counts:
                counts[d] += 1
    return [counts[d] for d in sorted(counts)]


def count_since(pet_id: str | None, since: datetime, short_only: bool = False) -> int:
    q = "SELECT count(*) FROM visits WHERE valid=1 AND ts>=?"
    args: list = [_iso(since)]
    if pet_id is None:
        q += " AND pet_id IS NULL"
    else:
        q += " AND pet_id=?"
        args.append(pet_id)
    if short_only:
        q += " AND duration_s>=0 AND duration_s<?"
        args.append(SHORT_VISIT_SECONDS)
    with db.db() as c:
        return c.execute(q, args).fetchone()[0]


def weight_window(pet_id: str, newer_days: float, older_days: float) -> list[float]:
    with db.db() as c:
        return [
            r["weight"]
            for r in c.execute(
                "SELECT weight FROM pet_weights WHERE pet_id=? AND ts>=? AND ts<?",
                (pet_id, _iso(_now() - timedelta(days=older_days)), _iso(_now() - timedelta(days=newer_days))),
            )
        ]


def first_seen_days(pet_id: str) -> float:
    with db.db() as c:
        r = c.execute("SELECT min(ts) FROM visits WHERE pet_id=?", (pet_id,)).fetchone()[0]
    return 0 if not r else (_now() - datetime.fromisoformat(r)).total_seconds() / 86400


def robot_online() -> bool:
    with db.db() as c:
        r = c.execute("SELECT is_online FROM snapshots ORDER BY ts DESC LIMIT 1").fetchone()
    return bool(r and r["is_online"])


# ---------------------------------------------------------------- alert rules
def _check_pet(pet_id: str, name: str) -> dict[str, str | None]:
    """Return {kind: message or None}. None = condition not present."""
    out: dict[str, str | None] = {k: None for k in KIND_LABEL}
    if first_seen_days(pet_id) < MIN_BASELINE_DAYS:
        return out  # not enough history to know what "normal" is yet

    base = daily_counts(pet_id, BASELINE_DAYS)
    normal = mean(base)
    sd = pstdev(base)
    last24 = count_since(pet_id, _now() - timedelta(hours=24))

    # 1) way more visits than normal (UTI / kidney / bladder early warning)
    threshold = max(FREQ_MIN, math.ceil(normal * FREQ_MULT), math.ceil(normal + 3 * sd))
    if last24 >= threshold:
        out["frequent_visits"] = f"{name}: {last24} visits in the last 24h (normal is ~{normal:.1f}/day)."

    # 2) hasn't gone in a long time
    with db.db() as c:
        last = c.execute(
            "SELECT max(ts) FROM visits WHERE pet_id=? AND valid=1", (pet_id,)
        ).fetchone()[0]
    if last and normal >= 1 and robot_online():
        hours = (_now() - datetime.fromisoformat(last)).total_seconds() / 3600
        if hours >= NO_VISIT_HOURS:
            unmatched = count_since(None, datetime.fromisoformat(last))
            extra = f" ({unmatched} unmatched visit(s) since then might be theirs.)" if unmatched else ""
            out["no_visit"] = f"{name}: no litter box visit in {hours:.0f} hours.{extra}"

    # 3) steady weight loss: last-7-day median vs the median from ~3-5 weeks ago
    recent = weight_window(pet_id, 0, 7)
    prior = weight_window(pet_id, 21, 35)
    if len(recent) >= 3 and len(prior) >= 3:
        now_w, then_w = median(recent), median(prior)
        drop = (then_w - now_w) / then_w * 100
        if drop >= WEIGHT_DROP_PCT:
            out["weight_drop"] = (
                f"{name}: weight down {drop:.1f}% in about a month ({then_w:.2f} → {now_w:.2f} lb)."
            )

    # 4) lots of short in-and-out visits (straining / discomfort)
    short_base = mean(daily_counts(pet_id, BASELINE_DAYS, short_only=True))
    short24 = count_since(pet_id, _now() - timedelta(hours=24), short_only=True)
    if short24 >= max(SHORT_MIN, math.ceil(short_base * 2 + 1)):
        out["short_visits"] = (
            f"{name}: {short24} very short visits (<{SHORT_VISIT_SECONDS:.0f}s) in the last 24h "
            f"(normal is ~{short_base:.1f}/day)."
        )
    return out


async def evaluate() -> list[str]:
    """Open/resolve alerts. Returns messages of newly opened alerts."""
    compute_durations()
    opened: list[str] = []
    now = db.utcnow()
    for pet_id, name in pet_names().items():
        results = _check_pet(pet_id, name)
        with db.db() as c:
            for kind, msg in results.items():
                row = c.execute(
                    "SELECT id FROM alerts WHERE pet_id=? AND kind=? AND resolved_at IS NULL",
                    (pet_id, kind),
                ).fetchone()
                if msg and not row:
                    c.execute(
                        "INSERT INTO alerts(pet_id,kind,message,opened_at) VALUES(?,?,?,?)",
                        (pet_id, kind, msg, now),
                    )
                    opened.append(msg)
                elif msg and row:
                    c.execute("UPDATE alerts SET message=? WHERE id=?", (msg, row["id"]))
                elif not msg and row:
                    c.execute("UPDATE alerts SET resolved_at=? WHERE id=?", (now, row["id"]))
    for msg in opened:
        log.warning("ALERT %s", msg)
        await notify.send("Litter box alert", msg, priority="high", tags="warning,cat")
    return opened


def active_alerts() -> list[dict]:
    names = pet_names()
    with db.db() as c:
        rows = c.execute(
            "SELECT * FROM alerts WHERE resolved_at IS NULL AND dismissed=0 ORDER BY opened_at DESC"
        ).fetchall()
    return [{**dict(r), "pet": names.get(r["pet_id"]), "label": KIND_LABEL.get(r["kind"], r["kind"])} for r in rows]


def alert_history(days: int = 90) -> list[dict]:
    names = pet_names()
    with db.db() as c:
        rows = c.execute(
            "SELECT * FROM alerts WHERE opened_at>=? ORDER BY opened_at DESC",
            (_iso(_now() - timedelta(days=days)),),
        ).fetchall()
    return [{**dict(r), "pet": names.get(r["pet_id"]), "label": KIND_LABEL.get(r["kind"], r["kind"])} for r in rows]


def dismiss(alert_id: int) -> None:
    with db.db() as c:
        c.execute("UPDATE alerts SET dismissed=1 WHERE id=?", (alert_id,))
