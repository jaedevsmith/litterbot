"""Push notifications via ntfy (https://ntfy.sh or self-hosted). Off unless NTFY_URL is set."""

from __future__ import annotations

import logging
import os

import aiohttp

from .config import env

log = logging.getLogger("litterbot.notify")

NTFY_URL = env("NTFY_URL")      # e.g. https://ntfy.sh/some-long-random-topic
NTFY_TOKEN = env("NTFY_TOKEN")  # optional, for protected topics


if NTFY_URL and not NTFY_URL.startswith(("http://", "https://")):
    log.warning("NTFY_URL doesn't look like a URL, ignoring it: %r", NTFY_URL[:40])
    NTFY_URL = ""


def enabled() -> bool:
    return bool(NTFY_URL)


async def send(title: str, message: str, priority: str = "default", tags: str = "cat") -> bool:
    if not NTFY_URL:
        return False
    headers = {"Title": title.encode("utf-8"), "Priority": priority, "Tags": tags}
    if NTFY_TOKEN:
        headers["Authorization"] = f"Bearer {NTFY_TOKEN}"
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as s:
            async with s.post(NTFY_URL, data=message.encode("utf-8")[:4000], headers=headers) as r:
                if r.status >= 300:
                    log.warning("ntfy returned %s: %s", r.status, await r.text())
                    return False
        return True
    except Exception as e:
        log.warning("ntfy send failed: %s", e)
        return False
