"""Manual watering started with other settings than the ones shown.

zigbee-herdsman-converters 26.111.0 (Zigbee2MQTT 2.14.2) replaced the
composite manual_default_settings with four plain keys. The integration
still published the composite, Zigbee2MQTT refused it ("No converter
available"), and the valve was opened anyway with whatever settings it had
in memory.

Two facts of Zigbee2MQTT shape the fix:
- the four keys share one converter, and a converter runs once per message:
  only one key per message is applied;
- each write sends all four settings to the valve, taking the missing ones
  from the Zigbee2MQTT state, and the state is only echoed when it worked.

The fake below reproduces both.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from custom_components.sonoff_swv import coordinator as coordinator_module

KEYS = ("irrigation_duration", "irrigation_mode", "irrigation_amount", "fail_safe")
STORED = {
    "irrigation_duration": 10,
    "irrigation_mode": "capacity",
    "irrigation_amount": 100,
    "fail_safe": 120,
}
WANTED = {
    "irrigation_duration": 15,
    "irrigation_mode": "duration",
    "irrigation_amount": 20,
    "fail_safe": 30,
}


class FakeZigbee2MQTT:
    """The part of Zigbee2MQTT that handles manual watering."""

    def __init__(self, hass, coordinator, *, grouped=False, refuse=()):
        self.coordinator = coordinator
        self.grouped = grouped
        self.refuse = set(refuse)
        self.on_write = None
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
        if self.on_write:
            self.on_write(message)
        if changed:
            self.publish()

    def publish(self):
        self.coordinator.update_from_device(json.loads(json.dumps(self.state)))


def fill_form(coordinator):
    device = coordinator.device
    device.manual_irrigation_duration = WANTED["irrigation_duration"]
    device.manual_irrigation_mode = WANTED["irrigation_mode"]
    device.manual_irrigation_amount = WANTED["irrigation_amount"]
    device.manual_fail_safe = WANTED["fail_safe"]


@pytest.fixture(autouse=True)
def _short_timeout(monkeypatch):
    monkeypatch.setattr(coordinator_module, "MANUAL_CONFIRM_TIMEOUT", 0.05, raising=False)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(
        coordinator_module.asyncio, "sleep", lambda _seconds: real_sleep(0.01)
    )


@pytest.mark.parametrize("grouped", [False, True], ids=["26.111+", "before 26.111"])
@pytest.mark.parametrize("state_known", [True, False])
async def test_valve_opens_with_the_settings_shown(make_coordinator, hass, grouped, state_known):
    if grouped and not state_known:
        pytest.skip("covered by test_old_format_unknown_does_not_open")
    coordinator = await make_coordinator()
    z2m = FakeZigbee2MQTT(hass, coordinator, grouped=grouped)
    if state_known:
        z2m.publish()
    fill_form(coordinator)

    await coordinator.async_start_manual_irrigation()
    await asyncio.sleep(0)

    assert z2m.opened_with == WANTED


async def test_old_format_unknown_does_not_open(make_coordinator, hass):
    """Old converters and no message seen yet: nothing opens on wrong settings."""
    coordinator = await make_coordinator()
    z2m = FakeZigbee2MQTT(hass, coordinator, grouped=True)
    fill_form(coordinator)

    await coordinator.async_start_manual_irrigation()

    assert z2m.opened_with is None
    assert hass.notifications


async def test_leftover_group_after_an_upgrade_is_ignored(make_coordinator, hass):
    """The Zigbee2MQTT state keeps the old group after an upgrade."""
    coordinator = await make_coordinator()
    z2m = FakeZigbee2MQTT(hass, coordinator)
    z2m.state["manual_default_settings"] = dict(STORED)
    z2m.publish()
    fill_form(coordinator)

    await coordinator.async_start_manual_irrigation()
    await asyncio.sleep(0)

    assert z2m.opened_with == WANTED


@pytest.mark.parametrize("refused", KEYS)
async def test_valve_stays_closed_when_a_setting_is_not_confirmed(
    make_coordinator, hass, refused
):
    coordinator = await make_coordinator()
    z2m = FakeZigbee2MQTT(hass, coordinator, refuse=[refused])
    z2m.publish()
    fill_form(coordinator)

    await coordinator.async_start_manual_irrigation()
    await asyncio.sleep(0)

    assert {"state": "ON"} not in z2m.messages
    assert z2m.opened_with is None
    assert hass.notifications, "the user must be told that the valve was not opened"

    # A later successful start clears the message.
    z2m.refuse.clear()
    await coordinator.async_start_manual_irrigation()
    await asyncio.sleep(0)
    assert z2m.opened_with == WANTED
    assert not hass.notifications


async def test_unchanged_settings_need_a_single_write(make_coordinator, hass):
    coordinator = await make_coordinator()
    z2m = FakeZigbee2MQTT(hass, coordinator)
    z2m.valve = dict(WANTED)
    z2m.state.update(WANTED)
    z2m.publish()
    fill_form(coordinator)

    await coordinator.async_start_manual_irrigation()

    assert len(z2m.messages) == 2, z2m.messages
    assert z2m.messages[-1] == {"state": "ON"}


async def test_stop_pressed_while_waiting_cancels_the_start(make_coordinator, hass):
    coordinator = await make_coordinator()
    z2m = FakeZigbee2MQTT(hass, coordinator)
    z2m.publish()
    fill_form(coordinator)

    start = asyncio.create_task(coordinator.async_start_manual_irrigation())
    await asyncio.sleep(0)
    await coordinator.async_stop_irrigation()
    await start

    assert {"state": "ON"} not in z2m.messages
    assert not hass.notifications, "a start cancelled by the user is not a failure"


async def test_second_press_while_waiting_is_ignored(make_coordinator, hass):
    coordinator = await make_coordinator()
    z2m = FakeZigbee2MQTT(hass, coordinator)
    z2m.publish()
    fill_form(coordinator)

    await asyncio.gather(
        coordinator.async_start_manual_irrigation(),
        coordinator.async_start_manual_irrigation(),
    )

    assert z2m.messages.count({"state": "ON"}) == 1
