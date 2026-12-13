# litterbot

Local history, health alerts and a dashboard for a Whisker Litter-Robot 4. Polls Whisker's cloud with
[pylitterbot](https://github.com/natekspencer/pylitterbot), keeps everything in SQLite, and serves a
dashboard + JSON API on port **8795**. A local LLM (Ollama) writes a weekly cat report, and is optional.

![Dashboard](docs/screenshots/dashboard.png)

<details>
<summary><b>More screenshots</b></summary>

**Charts:** weight, visits per day, litter/drawer levels, clean cycles, time-of-day heatmap
![Charts](docs/screenshots/charts.png)

**Fault + alert history**
![Faults and alerts](docs/screenshots/faults-alerts.png)

**Vet report** (print or Save as PDF)
![Vet report](docs/screenshots/vet-report.png)

**Phone** (works as a home-screen app)

<img src="docs/screenshots/mobile.png" width="320" alt="Mobile view">

</details>

<sub>Screenshots use made-up demo data and fictional cats.</sub>

## Features

- **Dashboard:** litter/drawer levels, cycles, per-cat weight trends, visits per day, time-of-day heatmap, activity log, controls
- **Health alerts** (plain statistics, no LLM), compared against each cat's own last 14 days:
  - **Frequent visits:** 24h visits at 2x normal or more (a classic early UTI/kidney sign)
  - **No visits:** a cat hasn't used the box in 18h
  - **Weight dropping:** down 5%+ vs ~4 weeks ago
  - **Short visits:** a pile of very short in-and-out visits (estimated time in the globe)
- **Weekly cat report:** Python computes the numbers, your local LLM writes a short note about each cat. Runs Sunday 8am by default.
- **Vet report:** printable page (or Save as PDF) with weight curves, visit patterns and alerts for 30–365 days
- **Fault history:** sensor/motor/pinch faults over time
- **Cat photos:** pulled from the Whisker app automatically, or click a cat's avatar to upload your own (auto-cropped to 256×256)
- **Phone-friendly** layout, and Add to Home Screen works on iPhone/Android with a proper app icon
- **Push notifications** via [ntfy](https://ntfy.sh) for alerts and the weekly report (optional)
- **Home Assistant** via REST sensors or MQTT auto-discovery (optional)

Alerts wait until a cat has 7 days of history, so the first week is quiet.

## Install

```bash
sudo git clone https://github.com/<you>/litterbot /opt/litterbot && sudo chown -R $USER: /opt/litterbot
cd /opt/litterbot
cp .env.example .env && chmod 600 .env
nano .env                      # Whisker email + password, TZ, optional ntfy/Ollama settings
docker compose up -d --build
docker logs -f litterbot       # watch for "Connected: 1 robot(s), N pet(s)" + the 30-day backfill
```

Dashboard: `http://<server-ip>:8795`. Keep it on your LAN / VPN. **Don't port-forward it.**

Update later with `git pull && docker compose up -d --build`. The database migrates itself.

The container uses `network_mode: host` so it can reach an Ollama instance that only listens on the
host's `127.0.0.1:11434`. If your Ollama is reachable some other way, set `OLLAMA_URL` and you can
switch compose back to normal port mapping.

## Weekly report (local LLM)

Set `OLLAMA_URL` and `OLLAMA_MODEL` in `.env` (defaults: `http://127.0.0.1:11434`, `qwen3:8b`).
The model is only handed pre-computed stats as JSON and told not to invent anything. If Ollama is
down, you still get a plain-numbers version. Hit **Generate now** on the dashboard to test it.
Schedule with `REPORT_DAY` (0=Mon…6=Sun) and `REPORT_HOUR`.

## Notifications

Pick a long random ntfy topic (anyone who guesses it can read it), subscribe to it in the ntfy app,
and set `NTFY_URL=https://ntfy.sh/<your-topic>` (or your self-hosted server + `NTFY_TOKEN`).
New alerts go out at high priority, and the weekly report goes out as a normal message.
Without ntfy, everything still shows on the dashboard.

## What gets stored (`data/`)

| | |
|---|---|
| `litterbot.db` → `snapshots` | every poll: status, litter %, drawer %, odometer |
| `activity` | the robot's raw event feed |
| `visits` | every weigh-in: valid/junk, matched cat, estimated duration |
| `pet_weights` | Whisker SmartScale per-cat weight history |
| `alerts`, `reports` | alert history, weekly reports |
| `token.json` | cached Whisker login token |
| `photos/` | cat thumbnails |

**Cat matching:** weigh-ins under 3 lb (a paw on the step) are junk. Valid ones go to the cat whose
recent weight is closest, within ±1.5 lb. If two cats are about equally close the visit stays "Unmatched".

**Visit length** is estimated as (clean cycle start − weigh-in − the robot's wait time). If another cat
or a sensor interrupt happens in between, it's marked unknown. Treat it as approximate and tune
`SHORT_VISIT_SECONDS` once you've seen your cats' real numbers.

All thresholds are in `.env.example`.

## API

| endpoint | |
|---|---|
| `GET /api/summary` | flat numbers for Home Assistant |
| `GET /api/status` · `/api/pets` · `/api/activity` | current state |
| `GET /api/weights` · `/api/visits/daily` · `/api/visits/hourly` · `/api/cycles/daily` · `/api/levels` | chart data |
| `GET /api/alerts` · `POST /api/alerts/{id}/dismiss` | health alerts |
| `GET /api/faults?days=90` | fault history |
| `GET /api/reports` · `POST /api/reports/generate` | weekly reports |
| `GET /report?days=90` · `GET /api/vet-report?days=90` | vet report page / data |
| `POST/GET/DELETE /api/pets/{id}/photo` | cat thumbnail |
| `POST /api/cmd/{clean,reset,nightlight_on,nightlight_off}` | controls |
| `POST /api/refresh` · `GET /healthz` | poll now / health |

If `CONTROL_TOKEN` is set, the write endpoints (controls, photo upload, generate report) need an
`X-Token` header. The dashboard asks for it once.

## Home Assistant

**REST sensors.** In `configuration.yaml`:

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
      # one block per cat: key is the Whisker pet name, lowercased, spaces -> _
      - name: "Cat 1 weight (7d)"
        value_template: "{{ value_json.pets.cat_1.weight_7d }}"
        unit_of_measurement: "lb"
```

**MQTT.** Set `MQTT_HOST` (+ user/pass) in `.env`. Sensors appear under the device "Litter-Robot (litterbot)".

HA's own Litter-Robot integration can run alongside this one.

## Caveats

- Whisker's API is unofficial and reverse-engineered. If it breaks, bump `pylitterbot` in `requirements.txt` and rebuild.
- This is a nudge to pay attention, not a diagnosis. If an alert keeps firing, call the vet.
