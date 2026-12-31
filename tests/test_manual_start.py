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

fake_z2m.py reproduces both.
"""

from __future__ import annotations

import asyncio

import pytest

from custom_components.sonoff_swv import coordinator as coordinator_module

from fake_z2m import KEYS, STORED, FakeZigbee2MQTT

WANTED = {
    "irrigation_duration": 15,
    "irrigation_mode": "duration",
    "irrigation_amount": 20,
    "fail_safe": 30,
}


def fill_form(coordinator):
    device = coordinator.device
    device.manual_irrigation_duration = WANTED["irrigation_duration"]
    device.manual_irrigation_mode = WANTED["irrigation_mode"]
    device.manual_irrigation_amount = WANTED["irrigation_amount"]
    device.manual_fail_safe = WANTED["fail_safe"]


@pytest.fixture(autouse=True)
def _short_timeout(monkeypatch):
    monkeypatch.setattr(coordinator_module, "MANUAL_CONFIRM_TIMEOUT", 0.05, raising=False)


@pytest.mark.parametrize(
    ("grouped", "state_known"),
    [(False, True), (False, False), (True, True)],
    ids=["26.111+", "26.111+, no message yet", "before 26.111"],
)
async def test_valve_opens_with_the_settings_shown(make_coordinator, hass, grouped, state_known):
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
