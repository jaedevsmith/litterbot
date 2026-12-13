# litterbot

Local history + dashboard for a Whisker Litter-Robot 4. Polls Whisker's cloud with
[pylitterbot](https://github.com/natekspencer/pylitterbot), keeps everything in SQLite,
serves a dashboard and a JSON API on port **8795**.

## Install

```bash
sudo mkdir -p /opt/litterbot && sudo chown $USER: /opt/litterbot
# copy/unzip this folder into /opt/litterbot, then:
cd /opt/litterbot
cp .env.example .env && chmod 600 .env
nano .env                      # Whisker email + password
docker compose up -d --build
docker logs -f litterbot       # watch for "Connected: 1 robot(s), 2 pet(s)" + the 30-day backfill
```

Dashboard: `http://<server-ip>:8795` (or your Tailscale name/IP from outside).
Don't port-forward 8795 on the router.

After the first login the token is cached in `data/token.json`, so restarts don't re-login.

## What gets stored (`data/litterbot.db`)

| table | what |
|---|---|
| `snapshots` | every poll: status, litter %, drawer %, odometer, last pet weight |
| `activity` | the robot's raw event feed (cat detected, cycles, weigh-ins, faults) |
| `visits` | every weigh-in pulled from the feed, flagged valid/junk, matched to a cat |
| `pet_weights` | Whisker SmartScale's per-cat weight history (their cleaned data) |
| `pets`, `robots`, `meta` | profiles, robot info, poll cursors |

Query it directly any time: `sqlite3 data/litterbot.db`.

**Cat matching:** weigh-ins under 3 lb (paw on the step) are junk. Valid ones are
assigned to the cat whose recent SmartScale median is closest, within ±1.5 lb.
If both cats are about equally close it stays "Unmatched" instead of guessing.
Tune with `MATCH_TOLERANCE_LBS` in `.env`.

## API

| endpoint | |
|---|---|
| `GET /api/summary` | flat numbers, built for Home Assistant |
| `GET /api/status` | robot + latest snapshot |
| `GET /api/pets` | per-cat weight, 7d median, 30-day change, visits |
| `GET /api/weights?days=90` | weight series per cat |
| `GET /api/visits/daily?days=30` | visits per day per cat |
| `GET /api/visits/hourly?days=30` | visits by hour of day per cat |
| `GET /api/cycles/daily?days=30` | clean cycles per day |
| `GET /api/levels?hours=168` | litter + drawer level series |
| `GET /api/activity?limit=100` | raw event log |
| `POST /api/refresh` | poll now |
| `POST /api/cmd/{clean,reset,nightlight_on,nightlight_off}` | controls (header `X-Token` if `CONTROL_TOKEN` set) |
| `GET /healthz` | poller health |

## Home Assistant, later

**Option A – REST sensors** (no extra containers). In `configuration.yaml`:

```yaml
rest:
  - resource: http://<server-ip>:8795/api/summary
    scan_interval: 300
    sensor:
      - name: "Litter level"
        value_template: "{{ value_json.litter_level }}"
        unit_of_measurement: "%"
      - name: "Waste drawer"
        value_template: "{{ value_json.waste_drawer_level }}"
        unit_of_measurement: "%"
      - name: "Litter cycles today"
        value_template: "{{ value_json.cycles_today }}"
      # one block per cat — key is the pet name from the Whisker app, lowercased, spaces -> _
      - name: "Cat 1 weight (7d)"
        value_template: "{{ value_json.pets.cat_1.weight_7d }}"
        unit_of_measurement: "lb"
      - name: "Cat 1 hours since litter box"
        value_template: "{{ value_json.pets.cat_1.hours_since_last_visit }}"
        unit_of_measurement: "h"
```

**Option B – MQTT auto-discovery.** Run Mosquitto, set `MQTT_HOST` (and user/pass) in
`.env`, `docker compose up -d`. Sensors show up in HA under the device
"Litter-Robot (litterbot)" by themselves.

HA's own Litter-Robot integration can run alongside this one. Use it for controls and
live automations, and use litterbot for long-term history.

## Caveats

- Whisker's API is unofficial and reverse-engineered. If it breaks, bump `pylitterbot` in
  `requirements.txt` and `docker compose up -d --build`.
- Without a start time Whisker only returns ~6 days of activity, so the first run asks for
  `BACKFILL_DAYS` (30). Whatever Whisker keeps beyond that is the most you'll get from before install.
