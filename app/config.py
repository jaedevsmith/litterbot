"""Env helpers. Docker's env_file parser can hand us a trailing comment as the value
(e.g. `NTFY_URL=   # note`), so a value that starts with '#' is treated as empty."""

import os


def env(name: str, default: str = "") -> str:
    v = os.environ.get(name)
    if v is None:
        return default
    v = v.strip()
    if v.startswith("#"):
        return default
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
        v = v[1:-1]
    return v
