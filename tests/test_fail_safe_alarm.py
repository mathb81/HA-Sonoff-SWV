"""The fail_safe alarm of the valve was received but never notified."""

from __future__ import annotations

import pytest

from custom_components.sonoff_swv.switch import NOTIFY_SWITCHES
from custom_components.sonoff_swv.texts import TEXTS


@pytest.fixture
def sent(monkeypatch):
    return []


async def _coordinator(make_coordinator, monkeypatch, sent, enabled):
    coordinator = await make_coordinator()

    async def _send(message):
        sent.append(message)

    monkeypatch.setattr(coordinator, "async_send_notification", _send)
    coordinator.data["notifications"] = {"fail_safe": enabled}
    return coordinator


async def test_fail_safe_is_notified_once(make_coordinator, hass, monkeypatch, sent):
    coordinator = await _coordinator(make_coordinator, monkeypatch, sent, True)

    for value in ("normal", "fail_safe", "water_shortage,fail_safe"):
        coordinator.update_from_device({"valve_abnormal_state": value})
    await hass.async_block_till_done()

    assert sent == [TEXTS["en"]["alarm_fail_safe"]]


async def test_fail_safe_is_silent_when_the_switch_is_off(
    make_coordinator, hass, monkeypatch, sent
):
    coordinator = await _coordinator(make_coordinator, monkeypatch, sent, False)

    for value in ("normal", "fail_safe"):
        coordinator.update_from_device({"valve_abnormal_state": value})
    await hass.async_block_till_done()

    assert sent == []


def test_fail_safe_has_a_switch_and_its_texts():
    assert "notify_fail_safe" in {d.key for d in NOTIFY_SWITCHES}
    for language, table in TEXTS.items():
        assert table.get("alarm_fail_safe"), language
        assert table.get("manual_not_started"), language
