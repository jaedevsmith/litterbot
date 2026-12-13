"""Weekly cat report: Python computes the numbers, the local LLM (Ollama) writes them up."""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from statistics import mean, median

import aiohttp

from . import db, notify
from .config import env
from .analytics import FAULTS, TZ, pet_names
from .health import SHORT_VISIT_SECONDS, weight_window

log = logging.getLogger("litterbot.reporter")

OLLAMA_URL = env("OLLAMA_URL", "http://127.0.0.1:11434")
OLLAMA_MODEL = env("OLLAMA_MODEL", "qwen3:8b")
REPORT_DAY = int(os.environ.get("REPORT_DAY", "6"))     # 0=Mon ... 6=Sun
REPORT_HOUR = int(os.environ.get("REPORT_HOUR", "8"))   # local time
NIGHT = set(range(22, 24)) | set(range(0, 6))           # 10pm-6am

SYSTEM_PROMPT = """You write a short weekly health note about a household's cats, based on litter box data.
Rules:
- Use ONLY the numbers in the JSON. Never invent numbers, causes, or diagnoses.
- One short paragraph per cat (2-4 sentences), then one line about the litter robot.
- Lead with whether the week looked normal for that cat. Compare this week to their prior weeks.
- Call out anything notable: weight change over 3%, visits per day up or down by more than ~30%,
  more night visits, more very-short visits, any alerts. If something is notable, say it's worth
  keeping an eye on and to check with the vet if it continues. Don't be alarmist about small changes.
- If a value is null, there wasn't enough data; skip it or say so briefly.
- Plain text, no headers, no bullet points, no markdown. Casual, friendly tone."""


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _r(x, n=2):
    return None if x is None else round(x, n)


def _visits(c, pet_id, start: datetime, end: datetime):
    return c.execute(
        "SELECT ts, duration_s FROM visits WHERE pet_id=? AND valid=1 AND ts>=? AND ts<?",
        (pet_id, _iso(start), _iso(end)),
    ).fetchall()


def build_stats(now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    wk = now - timedelta(days=7)
    prior_start = now - timedelta(days=28)
    stats = {
        "period": f"{wk.astimezone(TZ):%b %d} - {now.astimezone(TZ):%b %d, %Y}",
        "cats": [],
        "robot": {},
    }
    with db.db() as c:
        for pid, name in pet_names().items():
            this = _visits(c, pid, wk, now)
            prior = _visits(c, pid, prior_start, wk)
            if not this and not prior:
                continue

            def night_pct(rows):
                if not rows:
                    return None
                n = sum(1 for r in rows if datetime.fromisoformat(r["ts"]).astimezone(TZ).hour in NIGHT)
                return round(n / len(rows) * 100)

            def shorts(rows):
                return sum(1 for r in rows if r["duration_s"] is not None and 0 <= r["duration_s"] < SHORT_VISIT_SECONDS)

            def med_dur(rows):
                ds = [r["duration_s"] for r in rows if r["duration_s"] is not None and r["duration_s"] >= 0]
                return round(median(ds)) if ds else None

            recent_w = weight_window(pid, 0, 7)
            month_w = weight_window(pid, 21, 35)
            w_now = median(recent_w) if recent_w else None
            w_then = median(month_w) if month_w else None
            alerts = [
                r["message"]
                for r in c.execute(
                    "SELECT message FROM alerts WHERE pet_id=? AND opened_at>=?", (pid, _iso(wk))
                )
            ]
            stats["cats"].append(
                {
                    "name": name,
                    "weight_lb_this_week": _r(w_now),
                    "weight_lb_4_weeks_ago": _r(w_then),
                    "weight_change_pct": _r((w_now - w_then) / w_then * 100, 1) if (w_now and w_then) else None,
                    "visits_per_day_this_week": _r(len(this) / 7, 1),
                    "visits_per_day_prior_3_weeks": _r(len(prior) / 21, 1) if prior else None,
                    "night_visit_pct_this_week": night_pct(this),
                    "night_visit_pct_prior_3_weeks": night_pct(prior),
                    "median_visit_seconds_this_week": med_dur(this),
                    "very_short_visits_this_week": shorts(this),
                    "very_short_visits_per_week_prior": _r(shorts(prior) / 3, 1) if prior else None,
                    "alerts_this_week": alerts,
                }
            )
        unmatched = c.execute(
            "SELECT count(*) FROM visits WHERE valid=1 AND pet_id IS NULL AND ts>=?", (_iso(wk),)
        ).fetchone()[0]
        cycles = c.execute(
            "SELECT count(*) FROM activity WHERE action='Clean Cycle Complete' AND ts>=?", (_iso(wk),)
        ).fetchone()[0]
        fault_rows = c.execute(
            f"SELECT action, count(*) n FROM activity WHERE ts>=? AND action IN ({','.join('?' * len(FAULTS))}) GROUP BY action",
            (_iso(wk), *FAULTS),
        ).fetchall()
        stats["robot"] = {
            "clean_cycles_this_week": cycles,
            "faults_this_week": {r["action"]: r["n"] for r in fault_rows},
            "visits_not_matched_to_a_cat": unmatched,
        }
    return stats


def _fallback_text(stats: dict) -> str:
    lines = []
    for cat in stats["cats"]:
        lines.append(
            f"{cat['name']}: {cat['weight_lb_this_week']} lb (4 wks ago {cat['weight_lb_4_weeks_ago']}), "
            f"{cat['visits_per_day_this_week']} visits/day (prior {cat['visits_per_day_prior_3_weeks']}), "
            f"{len(cat['alerts_this_week'])} alert(s)."
        )
    r = stats["robot"]
    lines.append(f"Robot: {r['clean_cycles_this_week']} cycles, faults: {r['faults_this_week'] or 'none'}.")
    return "\n".join(lines) + "\n\n(Local LLM was unreachable, so this is the plain-numbers version.)"


async def _ask_llm(stats: dict) -> str:
    payload = {
        "model": OLLAMA_MODEL,
        "stream": False,
        "think": False,
        "options": {"temperature": 0.3, "num_ctx": 4096},
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": "/no_think\nThis week's data:\n" + json.dumps(stats, indent=1)},
        ],
    }
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300)) as s:
        async with s.post(f"{OLLAMA_URL}/api/chat", json=payload) as r:
            r.raise_for_status()
            data = await r.json()
    text = data.get("message", {}).get("content", "")
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    if not text:
        raise RuntimeError("empty response from model")
    return text


async def generate(push: bool = True) -> dict:
    stats = build_stats()
    model = OLLAMA_MODEL
    try:
        body = await _ask_llm(stats)
    except Exception as e:
        log.warning("LLM report failed (%s); using plain version", e)
        body, model = _fallback_text(stats), None
    local_today = datetime.now(TZ).date().isoformat()
    with db.db() as c:
        cur = c.execute(
            "INSERT INTO reports(week_start,created_at,body,stats_json,model) VALUES(?,?,?,?,?)",
            (local_today, db.utcnow(), body, json.dumps(stats), model),
        )
        rid = cur.lastrowid
    if push:
        await notify.send(f"Weekly cat report ({stats['period']})", body, tags="cat,memo")
    return {"id": rid, "body": body, "model": model, "stats": stats}


async def maybe_run() -> None:
    """Called every few minutes; fires once on REPORT_DAY at/after REPORT_HOUR."""
    now_local = datetime.now(TZ)
    if now_local.weekday() != REPORT_DAY or now_local.hour < REPORT_HOUR:
        return
    if db.get_meta("last_weekly_report") == now_local.date().isoformat():
        return
    db.set_meta("last_weekly_report", now_local.date().isoformat())
    log.info("Generating weekly report")
    await generate(push=True)


def list_reports(limit: int = 12) -> list[dict]:
    with db.db() as c:
        return [
            dict(r)
            for r in c.execute(
                "SELECT id, week_start, created_at, body, model FROM reports ORDER BY id DESC LIMIT ?", (limit,)
            )
        ]
