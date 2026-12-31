"""A fake Zigbee2MQTT for manual watering (both formats of its settings)."""

from __future__ import annotations

import asyncio
import json

KEYS = ("irrigation_duration", "irrigation_mode", "irrigation_amount", "fail_safe")
STORED = {
    "irrigation_duration": 10,
    "irrigation_mode": "capacity",
    "irrigation_amount": 100,
    "fail_safe": 120,
}


class FakeZigbee2MQTT:
    """The part of Zigbee2MQTT that handles manual watering."""

    def __init__(self, hass, coordinator, *, grouped=False, refuse=()):
        self.coordinator = coordinator
        self.grouped = grouped
        self.refuse = set(refuse)
        self.valve = dict(STORED)
        self.opened_with = None
        self.state = {"state": "OFF"}
        if grouped:
            self.state["manual_default_settings"] = dict(STORED)
        else:
            self.state.update(STORED)
        self.messages = []
        hass.mqtt_published = self

    def append(self, item):
        message = json.loads(item[1])
        self.messages.append(message)
        asyncio.get_running_loop().call_soon(self._handle, message)

    def _handle(self, message):
        changed = False
        if self.grouped and "manual_default_settings" in message:
            self.valve = {k: message["manual_default_settings"][k] for k in KEYS}
            self.state["manual_default_settings"] = dict(self.valve)
            changed = True
        if not self.grouped:
            # One converter for the four keys: only the first one is used.
            key = next((k for k in message if k in KEYS), None)
            if key and key not in self.refuse:
                self.valve = {k: self.state[k] for k in KEYS} | {key: message[key]}
                self.state.update(self.valve)
                changed = True
        if message.get("state") == "ON":
            self.opened_with = dict(self.valve)
            self.state["state"] = "ON"
            changed = True
        if message.get("state") == "OFF":
            self.state["state"] = "OFF"
            changed = True
        if changed:
            self.publish()

    def publish(self):
        self.coordinator.update_from_device(json.loads(json.dumps(self.state)))
