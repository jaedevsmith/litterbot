"""Optional MQTT publisher with Home Assistant auto-discovery.

Off unless MQTT_HOST is set. When on, every poll publishes the /api/summary numbers
and HA creates the sensors by itself (device: "Litter-Robot (litterbot)").
"""

from __future__ import annotations

import json
import logging
import os

from . import analytics

log = logging.getLogger("litterbot.mqtt")

MQTT_HOST = os.environ.get("MQTT_HOST", "")
MQTT_PORT = int(os.environ.get("MQTT_PORT", "1883"))
MQTT_USER = os.environ.get("MQTT_USER", "")
MQTT_PASS = os.environ.get("MQTT_PASS", "")
BASE = os.environ.get("MQTT_BASE_TOPIC", "litterbot")
DISCOVERY = os.environ.get("MQTT_DISCOVERY_PREFIX", "homeassistant")

DEVICE = {
    "identifiers": ["litterbot"],
    "name": "Litter-Robot (litterbot)",
    "manufacturer": "Whisker",
    "model": "Litter-Robot 4",
}

# (key in summary, friendly name, unit, device_class, state_class)
ROBOT_SENSORS = [
    ("status", "Status", None, None, None),
    ("litter_level", "Litter level", "%", None, "measurement"),
    ("waste_drawer_level", "Waste drawer", "%", None, "measurement"),
    ("cycles_today", "Cycles today", None, None, "total_increasing"),
    ("cycles_per_day_7d", "Cycles per day (7d avg)", None, None, "measurement"),
]
PET_SENSORS = [
    ("weight", "weight", "lb", "weight", "measurement"),
    ("weight_7d", "weight (7d median)", "lb", "weight", "measurement"),
    ("weight_change_30d", "weight change (30d)", "lb", None, "measurement"),
    ("visits_today", "visits today", None, None, "total_increasing"),
    ("visits_per_day_7d", "visits per day (7d)", None, None, "measurement"),
    ("hours_since_last_visit", "hours since last visit", "h", None, "measurement"),
]


class MqttBridge:
    def __init__(self) -> None:
        self.enabled = bool(MQTT_HOST)
        self.client = None
        self._announced: set[str] = set()

    def start(self) -> None:
        import paho.mqtt.client as mqtt

        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="litterbot")
        if MQTT_USER:
            self.client.username_pw_set(MQTT_USER, MQTT_PASS)
        self.client.will_set(f"{BASE}/availability", "offline", retain=True)
        self.client.connect_async(MQTT_HOST, MQTT_PORT)
        self.client.loop_start()
        log.info("MQTT enabled -> %s:%s", MQTT_HOST, MQTT_PORT)

    def stop(self) -> None:
        if self.client:
            self.client.publish(f"{BASE}/availability", "offline", retain=True)
            self.client.loop_stop()
            self.client.disconnect()

    def _announce(self, uid: str, name: str, state_topic: str, unit, dclass, sclass) -> None:
        if uid in self._announced:
            return
        cfg = {
            "name": name,
            "unique_id": f"litterbot_{uid}",
            "state_topic": state_topic,
            "availability_topic": f"{BASE}/availability",
            "device": DEVICE,
        }
        if unit:
            cfg["unit_of_measurement"] = unit
        if dclass:
            cfg["device_class"] = dclass
        if sclass:
            cfg["state_class"] = sclass
        self.client.publish(f"{DISCOVERY}/sensor/litterbot/{uid}/config", json.dumps(cfg), retain=True)
        self._announced.add(uid)

    async def publish(self) -> None:
        if not self.client:
            return
        s = analytics.summary()
        self.client.publish(f"{BASE}/availability", "online", retain=True)
        for key, name, unit, dc, sc in ROBOT_SENSORS:
            topic = f"{BASE}/{key}"
            self._announce(key, name, topic, unit, dc, sc)
            if s.get(key) is not None:
                self.client.publish(topic, str(s[key]), retain=True)
        for pkey, p in s["pets"].items():
            for key, name, unit, dc, sc in PET_SENSORS:
                uid = f"{pkey}_{key}"
                topic = f"{BASE}/pets/{pkey}/{key}"
                self._announce(uid, f"{p['name']} {name}", topic, unit, dc, sc)
                if p.get(key) is not None:
                    self.client.publish(topic, str(p[key]), retain=True)
