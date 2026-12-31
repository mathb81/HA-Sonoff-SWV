from __future__ import annotations

import json
import logging
import asyncio
import copy
from functools import partial
from typing import Any

from homeassistant.components import mqtt, persistent_notification
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_point_in_time
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
)
from homeassistant.util import dt as dt_util

from .mapper import (
    SEASONAL_MONTHS,
    build_payload_for_attribute,
    build_payload_for_group,
    get_mapping,
)
from .models.device import Device
from .mqtt import async_subscribe
from .irrigation_history import (
    build_event_from_status,
    prune_history,
    upsert_event,
)
from datetime import datetime, timedelta
from .irrigation_plans import (
    form_values_from_plan,
    normalize_plan,
    plan_from_form,
    plan_matches,
    remove_plan,
    upsert_plan,
    PLAN_DEFAULTS,
)
from .const import DOMAIN
from .storage import SonoffStorage
from .entity_resolver import find_mqtt_entity
from .next_irrigation import next_event
from .texts import normalize_language, translate

# Tempo concesso per confermare un piano scritto. Zigbee2MQTT scarta un piano
# non valido (lo segnala solo nel suo log) e una valvola che non risponde non
# lo memorizza: senza conferma il piano precedente torna nell'archivio.
#
# Conferma = eco di irrigation_plan_settings con il create_datetime della
# scrittura: Zigbee2MQTT la pubblica entro un secondo solo se la scrittura è
# andata a buon fine. La valvola invece NON invia irrigation_plan_report dopo
# una scrittura (solo quando rientra nella rete): un report che descrive il
# piano scritto vale comunque come conferma. Dati catturati su SWV-ZFE il
# 2026-11-19.
PLAN_CONFIRM_TIMEOUT = timedelta(minutes=2)

# Tempo concesso a Zigbee2MQTT per confermare ogni impostazione manuale (secondi).
# Senza conferma la valvola non viene aperta.
MANUAL_CONFIRM_TIMEOUT = 15

# Impostazioni manuali in Zigbee2MQTT. Dalla versione 26.111.0 di
# zigbee-herdsman-converters sono chiavi semplici; prima erano riunite nel
# gruppo manual_default_settings.
MANUAL_GROUP = "manual_default_settings"
MANUAL_KEYS = (
    "irrigation_duration",
    "irrigation_mode",
    "irrigation_amount",
    "fail_safe",
)

# Gruppi di impostazioni trattati come bozza: scrivono sul device
# solo quando un bottone chiama publish_attribute(..., force=True).
DRAFT_GROUPS = (
    "irrigation_plan_settings",
    "manual_default_settings",
    "seasonal_watering_adjustment",
)

NOTIFY_DEFAULTS = {
    "channel": None,
    "target": None,
    "device_label": None,
    "plan_warning": False,
    "plan_start": False,
    "plan_end": False,
    "valve_open": False,
    "valve_close": False,
    "water_shortage": False,
    "water_leak": False,
    "fail_safe": False,
    "battery_low": False,
    "battery_threshold": 20,
    "warning_minutes": 15,
}

# Punti percentuali sopra la soglia per riarmare l'avviso di batteria scarica.
BATTERY_HYSTERESIS = 5

def _as_int(value) -> int | None:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _same_moment(first, second) -> bool:
    """Due date ISO indicano lo stesso istante? False se una manca o non è valida."""
    if not first or not second:
        return False
    try:
        return datetime.fromisoformat(str(first)) == datetime.fromisoformat(str(second))
    except ValueError:
        return False


# Condizione di valve_abnormal_state -> (impostazione, messaggio).
ALARM_CONDITIONS = {
    "water_shortage": ("water_shortage", "alarm_water_shortage"),
    "water_leakage": ("water_leak", "alarm_water_leak"),
    "fail_safe": ("fail_safe", "alarm_fail_safe"),
}

# Tipo di notifica -> piattaforma delle entità notify.
NOTIFY_CHANNEL_PLATFORM = {
    "telegram": "telegram_bot",
    "app": "mobile_app",
}

_LOGGER = logging.getLogger(__name__)


HISTORY_PERIOD_24_HOURS = "24_hours"
HISTORY_PERIOD_30_DAYS = "30_days"
HISTORY_PERIOD_180_DAYS = "180_days"

HISTORY_PERIODS = (
    HISTORY_PERIOD_24_HOURS,
    HISTORY_PERIOD_30_DAYS,
    HISTORY_PERIOD_180_DAYS,
)

DEFAULT_HISTORY_PERIOD = HISTORY_PERIOD_24_HOURS

HISTORY_PERIOD_MQTT_TYPE = {
    HISTORY_PERIOD_24_HOURS: "24_hours",
    HISTORY_PERIOD_30_DAYS: "30_days",
    HISTORY_PERIOD_180_DAYS: "6_months",
}


class SonoffSWVCoordinator(
    DataUpdateCoordinator[dict[str, Any]],
):
    """Coordinator for Sonoff SWV integration."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        device_name: str,
        ieee: str | None = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"Sonoff SWV-ZFE {device_name}",
        )

        self.hass = hass

        # One storage file per valve (config entry): with a shared file
        # several valves would overwrite each other's plans and settings.
        self.storage = SonoffStorage(
            hass,
            entry_id,
            ieee,
        )

        self.device_name = device_name

        # IEEE address coming from the config entry (resolved once, at
        # config_flow time, via the HA device_registry). This is the
        # authoritative source for device.ieee: it must NOT depend on
        # waiting for an MQTT state payload to arrive, since those are
        # not retained and may take a long time to show up after a
        # restart (e.g. battery-powered / event-driven devices).
        self._configured_ieee = ieee

        self.topic_state = f"zigbee2mqtt/{device_name}"

        self.topic_set = f"zigbee2mqtt/{device_name}/set"

        self.data: dict[str, Any] = {}

        self.device = Device()

        if self._configured_ieee:
            self.device.ieee = self._configured_ieee

        # Local integration setting.
        #
        # This is intentionally NOT part of Device
        # because the selected history period is not
        # a property of the Sonoff device.
        self.irrigation_history_period = DEFAULT_HISTORY_PERIOD

        # Timer del preavviso (uno solo, vedi _reschedule_warning).
        self._warning_unsub = None
        self._warning_key = None
        self._warning_fire = None

        # Un timer per ogni piano scritto in attesa di conferma dal device.
        self._plan_timers: dict[str, Any] = {}

        # Avvio manuale: ultime impostazioni viste in Zigbee2MQTT, avvio in
        # corso (None = nessuno, o annullato) e conferma attesa.
        self._manual_state: dict[str, Any] = {}
        self._manual_start: object | None = None
        self._manual_echo: tuple[dict[str, Any], asyncio.Future] | None = None

        _LOGGER.info(
            "Coordinator initialized for topic %s (ieee=%s)",
            self.topic_state,
            self.device.ieee or "unknown",
        )

    def get_mqtt_entity_id(
        self,
        mqtt_key: str,
    ) -> str | None:
        """Return the MQTT entity_id for a Zigbee2MQTT property."""

        if not self.device.ieee:
            return None

        return find_mqtt_entity(
            self.hass,
            self.device.ieee,
            mqtt_key,
        )

    async def async_initialize(
        self,
    ) -> None:
        """Load stored data."""

        self.data = await self.storage.load()

        stored_device = self.data.get(
            "device",
            {},
        )

        if stored_device:
            self.device = Device.from_storage_dict(
                stored_device,
            )

        # The config entry's IEEE is always authoritative, even after
        # restoring a previously stored Device snapshot: it is resolved
        # from the HA device_registry at config_flow time and does not
        # depend on MQTT payload timing. This also self-heals any old
        # storage snapshot saved before this mechanism existed (empty
        # or stale ieee).
        if self._configured_ieee:
            self.device.ieee = self._configured_ieee

        self.irrigation_history_period = self.data.get(
            "irrigation_history_period",
            DEFAULT_HISTORY_PERIOD,
        )

        if self.irrigation_history_period not in HISTORY_PERIODS:
            self.irrigation_history_period = DEFAULT_HISTORY_PERIOD

        self.async_set_updated_data(
            self.data,
        )

    async def async_set_history_period(
        self,
        period: str,
    ) -> None:
        """Set and persist the selected history period."""

        if period not in HISTORY_PERIODS:
            _LOGGER.warning(
                "Invalid irrigation history period: %s",
                period,
            )
            return

        self.irrigation_history_period = period

        self.data["irrigation_history_period"] = period

        await self.async_save()

        self.async_set_updated_data(
            self.data,
        )

        _LOGGER.debug(
            "Irrigation history period set to %s",
            period,
        )

    def update_from_device(
        self,
        payload: dict[str, Any],
    ) -> None:
        """Update Device from Zigbee2MQTT payload."""

        _LOGGER.debug(
            "Coordinator update: %s",
            payload,
        )

        previous_state = self.device.state

        self._update_device_from_payload(
            payload,
        )

        _LOGGER.debug(
            "Device model updated: %s",
            self.device,
        )

        if "irrigation_schedule_status" in payload:

            event = build_event_from_status(
                self.device.irrigation_schedule_status,
            )

            if event is not None:

                history = self.data.get(
                    "irrigation_history",
                    [],
                )

                history = upsert_event(
                    history,
                    event,
                )

                self.data["irrigation_history"] = prune_history(
                    history,
                )

        self._check_manual_echo(payload)

        settings = payload.get("irrigation_plan_settings")

        if isinstance(settings, dict):
            self._check_plan_echo(settings)

        report = payload.get("irrigation_plan_report")

        if isinstance(report, dict):
            self._check_plan_confirmation(report)

        if isinstance(report, dict) and report != self.data.get("last_plan_report"):

            plan = normalize_plan(
                report,
                "report",
                datetime.now().astimezone(),
            )

            if plan is not None:
                self.data["irrigation_plans"] = upsert_plan(
                    self.data.get("irrigation_plans", {}),
                    plan,
                )

            self.data["last_plan_report"] = report

        self._process_notifications(payload, previous_state)

        self._reschedule_warning()

        self.data["device"] = self.device.to_storage_dict()

        self.async_set_updated_data(
            self.data,
        )

        self.hass.async_create_task(
            self.async_save(),
        )

    def _update_device_from_payload(
        self,
        payload: dict[str, Any],
    ) -> None:
        """Normalize Zigbee2MQTT payload into flat Device model."""

        self.device.update_from_z2m_payload(
            payload,
        )

        # The MQTT payload's own "device.ieeeAddr" field (when present)
        # is a secondary confirmation, but the config-entry-resolved
        # IEEE remains authoritative -- it must never be overwritten by
        # a payload, since that would reintroduce the "wait for MQTT to
        # find out who I am" fragility this was meant to remove.
        if self._configured_ieee:
            self.device.ieee = self._configured_ieee

    async def publish_attribute(
        self,
        attribute: str,
        force: bool = False,
    ) -> None:
        """Publish changed Device attribute.

        Attributes belonging to a composite group (irrigation_plan_settings,
        manual_default_settings, valve_alarm_settings)
        are published as the full group payload, not the single field: the
        zigbee-herdsman-converters SWV-ZFE converter (>=26.90.0) requires
        atomic writes for these composites and silently mishandles partial
        payloads. Direct attributes (no group) are unaffected.
        """

        mapping = get_mapping(
            attribute,
        )

        # I campi del piano sono una bozza: non scrivono sul device finché
        # non viene premuto il bottone di salvataggio (force=True).
        if (
            mapping is not None
            and mapping.group in DRAFT_GROUPS
            and not force
        ):
            _LOGGER.debug(
                "Draft field %s changed: not published",
                attribute,
            )
            return

        if mapping is not None and mapping.group is not None:

            payload = build_payload_for_group(
                self.device,
                mapping.group,
            )

        else:

            payload = build_payload_for_attribute(
                self.device,
                attribute,
            )

        if not payload:
            return

        await mqtt.async_publish(
            self.hass,
            self.topic_set,
            json.dumps(payload),
            qos=0,
            retain=False,
        )

        self.data["device"] = self.device.to_storage_dict()

        await self.async_save()

        self.async_set_updated_data(
            self.data,
        )

    async def publish_command(
        self,
        command: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        """Publish MQTT command."""

        mqtt_payload = {
            command: payload or {},
        }

        _LOGGER.debug(
            "Publishing MQTT command %s: %s",
            command,
            mqtt_payload,
        )

        await mqtt.async_publish(
            self.hass,
            self.topic_set,
            json.dumps(mqtt_payload),
            qos=0,
            retain=False,
        )

    async def async_archive_plan_from_form(self) -> None:
        """Archivia il piano attualmente nel form (dopo un salvataggio da HA)."""
        raw = plan_from_form(
            lambda attr: getattr(self.device, attr, None),
            self.device.irrigation_plan_index,
        )
        plan = normalize_plan(raw, "ha_write", datetime.now().astimezone())

        if plan is None:
            return

        # Il piano resta "in attesa" finché la scrittura non è confermata
        # (eco di Zigbee2MQTT o report): va ricordato il piano di prima.
        self._track_plan_write(plan)

        self.data["irrigation_plans"] = upsert_plan(
            self.data.get("irrigation_plans", {}),
            plan,
        )

        self._reschedule_warning()

        self.async_set_updated_data(self.data)
        await self.async_save()

    def _track_plan_write(self, plan: dict) -> None:
        """Mette un piano appena scritto in attesa della conferma del device."""
        key = str(plan["plan_index"])
        pending = self.data.setdefault("plan_pending", {})

        if key in pending:
            # Riscritto prima della conferma: il piano da ripristinare resta
            # l'ultimo confermato, non la scrittura ancora in attesa.
            previous = pending[key].get("previous")
        else:
            previous = self.data.get("irrigation_plans", {}).get(key)

        pending[key] = {
            "previous": copy.deepcopy(previous),
            "written": copy.deepcopy(plan),
            "deadline": (dt_util.now() + PLAN_CONFIRM_TIMEOUT).isoformat(),
        }

        self.data.setdefault("plan_failed", {}).pop(key, None)
        persistent_notification.async_dismiss(self.hass, self._plan_notification_id(key))

        self._schedule_plan_confirmation(key)

    def _schedule_plan_confirmation(self, key: str) -> None:
        """Programma (o riprogramma dopo un riavvio) la scadenza della conferma."""
        self._cancel_plan_confirmation(key)

        info = self.data.get("plan_pending", {}).get(key)
        if info is None:
            return

        now = dt_util.now()
        try:
            deadline = datetime.fromisoformat(str(info.get("deadline")))
        except ValueError:
            deadline = now

        self._plan_timers[key] = async_track_point_in_time(
            self.hass,
            partial(self._plan_confirmation_expired, key),
            max(deadline, now),
        )

    def _cancel_plan_confirmation(self, key: str) -> None:
        cancel = self._plan_timers.pop(key, None)
        if cancel is not None:
            cancel()

    def _check_plan_echo(self, settings: dict) -> None:
        """Chiude l'attesa quando Zigbee2MQTT conferma la scrittura del piano.

        Dopo una scrittura accettata Zigbee2MQTT pubblica irrigation_plan_settings
        con i valori scritti, poi lo ripete in ogni messaggio. Conta solo l'eco
        con lo stesso slot e lo stesso create_datetime della scrittura in
        attesa: l'eco in cache di una scrittura precedente non conferma nulla.
        """
        key = str(_as_int(settings.get("plan_index")))
        info = self.data.get("plan_pending", {}).get(key)
        if info is None:
            return

        written = info.get("written") or {}
        if not _same_moment(settings.get("create_datetime"), written.get("create_datetime")):
            return

        self.data["plan_pending"].pop(key, None)
        self._cancel_plan_confirmation(key)
        _LOGGER.debug("Plan %s accepted by Zigbee2MQTT for %s", key, self.device_name)

    def _check_plan_confirmation(self, report: dict) -> None:
        """Chiude l'attesa di un piano quando il device ne invia il report.

        Zigbee2MQTT ripete in ogni messaggio l'ultimo report in cache: conta
        come conferma solo un report che descrive il piano scritto. Un report
        nuovo ma diverso vuol dire che il device ha un altro piano in quello
        slot: vale il report, e l'utente viene avvisato.
        """
        key = str(report.get("plan_index"))
        info = self.data.get("plan_pending", {}).get(key)
        if info is None:
            return

        if plan_matches(report, info.get("written")):
            self.data["plan_pending"].pop(key, None)
            self._cancel_plan_confirmation(key)
            _LOGGER.debug("Plan %s confirmed by %s", key, self.device_name)
            return

        if report == self.data.get("last_plan_report"):
            return

        self.data["plan_pending"].pop(key, None)
        self._cancel_plan_confirmation(key)
        self._report_plan_failure(key, "plan_mismatch")

    @callback
    def _plan_confirmation_expired(self, key: str, _now=None) -> None:
        """Nessuna conferma: torna il piano di prima e l'utente viene avvisato."""
        self._plan_timers.pop(key, None)

        info = self.data.get("plan_pending", {}).pop(key, None)
        if info is None:
            return

        plans = self.data.setdefault("irrigation_plans", {})
        previous = info.get("previous")
        if previous is None:
            plans.pop(key, None)
        else:
            plans[key] = previous

        self._report_plan_failure(key, "plan_not_confirmed")

        self._reschedule_warning()
        self.async_set_updated_data(self.data)
        self.hass.async_create_task(self.async_save())

    def _report_plan_failure(self, key: str, reason: str) -> None:
        self.data.setdefault("plan_failed", {})[key] = {
            "reason": reason,
            "at": dt_util.now().isoformat(),
        }

        plan = self.text("plan_name", n=key)
        message = self.text(
            reason,
            device=self.notify_label(),
            plan=plan,
            minutes=int(PLAN_CONFIRM_TIMEOUT.total_seconds() // 60),
        )

        _LOGGER.warning("%s", message)

        persistent_notification.async_create(
            self.hass,
            message,
            title=self.text("plan_not_saved_title"),
            notification_id=self._plan_notification_id(key),
        )

    def _forget_plan_write(self, key: str) -> None:
        """Dimentica attesa ed errore di uno slot (piano rimosso)."""
        self._cancel_plan_confirmation(key)
        self.data.get("plan_pending", {}).pop(key, None)
        self.data.get("plan_failed", {}).pop(key, None)
        persistent_notification.async_dismiss(self.hass, self._plan_notification_id(key))

    def _plan_notification_id(self, key: str) -> str:
        return f"{DOMAIN}_{self.device.ieee or self.device_name}_plan_{key}"

    def plan_write_warnings(self) -> list[str]:
        """Avvisi per i piani in attesa di conferma o non salvati."""
        warnings = [
            self.text("plan_sync_pending", plan=self.text("plan_name", n=key))
            for key in sorted(self.data.get("plan_pending", {}))
        ]
        warnings += [
            self.text("plan_sync_failed", plan=self.text("plan_name", n=key))
            for key in sorted(self.data.get("plan_failed", {}))
        ]
        return warnings

    async def async_load_plan_into_form(self, plan_index: int) -> None:
        """Popola il form con il piano archiviato, o con i default se non noto."""
        plan = self.data.get("irrigation_plans", {}).get(str(plan_index))

        if plan is None:
            plan = PLAN_DEFAULTS

        for attr, value in form_values_from_plan(plan).items():
            setattr(self.device, attr, value)

        self.data["device"] = self.device.to_storage_dict()
        self.async_set_updated_data(self.data)
        await self.async_save()

    async def async_forget_plan(self, plan_index: int) -> None:
        """Rimuove il piano dall'archivio (dopo un remove sul device)."""

        # Il device non azzera lo status dopo una rimozione: ricordo l'impronta
        # di quello status così da non segnalarlo come disallineamento.
        status = self.device.irrigation_schedule_status
        if isinstance(status, dict) and status.get("schedule_index") == plan_index:
            self.data["status_ignored"] = {
                "schedule_index": status.get("schedule_index"),
                "start_time": status.get("start_time"),
            }

        self.data["irrigation_plans"] = remove_plan(
            self.data.get("irrigation_plans", {}),
            plan_index,
        )

        self._forget_plan_write(str(plan_index))

        self._reschedule_warning()

        await self.async_load_plan_into_form(plan_index)

    async def async_remove_all_plans(
        self,
        command: str,
        indexes=range(6),
    ) -> None:
        """Rimuove tutti i piani dal device e svuota l'archivio."""

        for i in indexes:
            await self.publish_command(command, {"plan_index": i})
            await asyncio.sleep(2)

        # Il device non azzera lo status dopo le rimozioni: ne ricordo
        # l'impronta per non segnalarlo come disallineamento.
        status = self.device.irrigation_schedule_status
        if isinstance(status, dict) and status.get("schedule_status") == "standby":
            self.data["status_ignored"] = {
                "schedule_index": status.get("schedule_index"),
                "start_time": status.get("start_time"),
            }

        self.data["irrigation_plans"] = {}

        for key in list(self.data.get("plan_pending", {})) + list(
            self.data.get("plan_failed", {})
        ):
            self._forget_plan_write(key)

        self._reschedule_warning()

        await self.async_load_plan_into_form(self.device.irrigation_plan_index)

    async def _publish_valve(self, on: bool) -> None:
        await mqtt.async_publish(
            self.hass,
            self.topic_set,
            json.dumps({"state": "ON" if on else "OFF"}),
            qos=0,
            retain=False,
        )

    async def async_start_manual_irrigation(self) -> None:
        """Invia le impostazioni manuali e apre la valvola solo se confermate."""

        # Se è già aperta non si tocca niente: non si riavvia un'irrigazione in corso.
        if self.device.state == "ON":
            _LOGGER.warning("Valvola già aperta: avvio manuale ignorato")
            return

        if self._manual_start is not None:
            _LOGGER.warning("Avvio manuale già in corso: richiesta ignorata")
            return

        start = self._manual_start = object()

        try:
            confirmed = await self._async_write_manual_settings()

            # Stop premuto (o integrazione scaricata) durante l'attesa.
            if self._manual_start is not start:
                return

            if not confirmed:
                self._report_manual_failure()
                return

            persistent_notification.async_dismiss(
                self.hass, self._manual_notification_id()
            )
            await self._publish_valve(True)
        finally:
            if self._manual_start is start:
                self._manual_start = None

    async def _async_write_manual_settings(self) -> bool:
        """Scrive le impostazioni manuali. True solo se sono tutte confermate.

        Zigbee2MQTT applica una sola di queste chiavi per messaggio e a ogni
        scrittura invia alla valvola anche le altre, prese dal proprio stato:
        si scrive una chiave alla volta, aspettando ogni volta lo stato
        aggiornato, che Zigbee2MQTT pubblica solo se la scrittura è riuscita.
        """
        wanted = build_payload_for_group(self.device, MANUAL_GROUP).get(
            MANUAL_GROUP, {}
        )

        self.data["device"] = self.device.to_storage_dict()
        await self.async_save()

        if self.data.get("manual_grouped"):
            return await self._async_publish_confirmed({MANUAL_GROUP: wanted}, wanted)

        known = self._manual_state
        changed = [key for key in wanted if known.get(key) != wanted[key]]

        # Sempre almeno una scrittura: porta alla valvola tutte le impostazioni.
        keys = changed or list(wanted)[:1]
        expected = {key: wanted[key] for key in wanted if key not in changed}

        for key in keys:
            expected[key] = wanted[key]
            if not await self._async_publish_confirmed({key: wanted[key]}, expected):
                return False

        return True

    async def _async_publish_confirmed(self, payload: dict, expected: dict) -> bool:
        """Pubblica e aspetta uno stato di Zigbee2MQTT con i valori attesi."""
        if self._manual_start is None:
            return False

        future = asyncio.get_running_loop().create_future()
        self._manual_echo = (dict(expected), future)

        try:
            await mqtt.async_publish(
                self.hass,
                self.topic_set,
                json.dumps(payload),
                qos=0,
                retain=False,
            )
            return await asyncio.wait_for(future, MANUAL_CONFIRM_TIMEOUT)
        except asyncio.TimeoutError:
            return False
        finally:
            self._manual_echo = None

    def _check_manual_echo(self, payload: dict) -> None:
        """Ricorda le impostazioni manuali pubblicate e chiude l'attesa."""
        # Dopo un aggiornamento Zigbee2MQTT tiene in cache anche il vecchio
        # gruppo: se ci sono le chiavi semplici, valgono quelle.
        if any(key in payload for key in MANUAL_KEYS):
            self.data["manual_grouped"] = False
            state = payload
        elif isinstance(payload.get(MANUAL_GROUP), dict):
            self.data["manual_grouped"] = True
            state = payload[MANUAL_GROUP]
        else:
            return

        self._manual_state = {key: state[key] for key in MANUAL_KEYS if key in state}

        if self._manual_echo is None:
            return

        expected, future = self._manual_echo
        if not future.done() and all(
            self._manual_state.get(key) == value for key, value in expected.items()
        ):
            future.set_result(True)

    def _cancel_manual_start(self) -> None:
        """Annulla un avvio manuale ancora in attesa di conferma."""
        self._manual_start = None
        if self._manual_echo is not None and not self._manual_echo[1].done():
            self._manual_echo[1].set_result(False)

    def _manual_notification_id(self) -> str:
        return f"{DOMAIN}_{self.device.ieee or self.device_name}_manual"

    def _report_manual_failure(self) -> None:
        message = self.text("manual_not_started", device=self.notify_label())

        _LOGGER.warning("%s", message)

        persistent_notification.async_create(
            self.hass,
            message,
            title=self.text("manual_not_started_title"),
            notification_id=self._manual_notification_id(),
        )

    async def async_stop_irrigation(self) -> None:
        """Chiude la valvola e annulla un avvio non ancora confermato."""
        self._cancel_manual_start()
        await self._publish_valve(False)

    def _reschedule_rain_expiry(self) -> None:
        """Un solo timer, alla fine del ritardo pioggia, per aggiornare lo stato."""
        if getattr(self, "_rain_unsub", None) is not None:
            self._rain_unsub()
        self._rain_unsub = None

        info = self.data.get("rain_delay")
        if not isinstance(info, dict):
            return

        try:
            end = datetime.fromisoformat(str(info.get("end")))
        except (ValueError, TypeError):
            return

        if end <= datetime.now(end.tzinfo):
            return

        self._rain_unsub = async_track_point_in_time(
            self.hass,
            self._rain_expired,
            end,
        )

    @callback
    def _rain_expired(self, _now) -> None:
        self._rain_unsub = None
        self.async_set_updated_data(self.data)

    async def async_set_rain_delay(self, hours: int | None) -> None:
        """Imposta il ritardo per pioggia, oppure lo annulla (hours vuoto).

        Il device vuole l'orario di fine in formato ISO con fuso orario,
        oppure "0" per annullare il ritardo.
        """
        now = datetime.now().astimezone().replace(microsecond=0)

        if hours:
            end = now + timedelta(hours=int(hours))
            value = end.isoformat()
            self.data["rain_delay"] = {
                "hours": int(hours),
                "set_at": now.isoformat(),
                "end": value,
            }
        else:
            value = "0"
            self.data.pop("rain_delay", None)

        await mqtt.async_publish(
            self.hass,
            self.topic_set,
            json.dumps({"rain_delay": value}),
            qos=0,
            retain=False,
        )

        self._reschedule_rain_expiry()
        self.async_set_updated_data(self.data)
        await self.async_save()

    async def async_reset_seasonal(self) -> None:
        """Riporta a 1.0 tutti i mesi della regolazione stagionale e li scrive."""
        for month in SEASONAL_MONTHS:
            setattr(self.device, f"seasonal_{month}", 1.0)

        # Gruppo completo, scritto sul device (force: è una bozza).
        await self.publish_attribute("seasonal_january", force=True)

    def notify_setting(self, key: str, default=None):
        return self.data.get("notifications", {}).get(
            key,
            NOTIFY_DEFAULTS.get(key, default),
        )

    def notify_channel(self) -> str | None:
        """Tipo di notifica scelto.

        Per le installazioni precedenti (destinatario salvato, tipo no) lo
        deduce dalla piattaforma del destinatario.
        """
        channel = self.data.get("notifications", {}).get("channel")
        if channel in NOTIFY_CHANNEL_PLATFORM:
            return channel

        target = self.notify_setting("target")
        if target:
            entry = er.async_get(self.hass).async_get(target)
            if entry is not None:
                for name, platform in NOTIFY_CHANNEL_PLATFORM.items():
                    if entry.platform == platform:
                        return name
        return None

    @property
    def language(self) -> str:
        """Lingua dei testi: quella di Home Assistant, altrimenti inglese."""
        return normalize_language(self.hass.config.language)

    def text(self, key: str, **kwargs) -> str:
        return translate(self.language, key, **kwargs)

    def notify_label(self) -> str:
        """Nome del device nei messaggi: quello scelto, altrimenti quello di Z2M."""
        label = self.notify_setting("device_label")
        if label and str(label).strip():
            return str(label).strip()
        return self.device_name.replace("_", " ")

    async def async_set_notify_setting(self, key: str, value) -> None:
        settings = dict(self.data.get("notifications", {}))
        if key == "channel" and value != self.notify_channel():
            # Cambiando tipo, il destinatario precedente non è più valido.
            settings["target"] = None
        settings[key] = value
        self.data["notifications"] = settings
        if key in ("plan_warning", "warning_minutes", "target", "channel"):
            self._reschedule_warning()
        if key in ("battery_low", "battery_threshold"):
            self._process_battery()
        self.async_set_updated_data(self.data)
        await self.async_save()

    async def async_send_notification(self, message: str) -> None:
        """Invia un messaggio al destinatario scelto (se ce n'è uno)."""
        target = self.notify_setting("target")
        if not target:
            return

        # Il nome del device evita confusioni con messaggi analoghi di
        # altri dispositivi.
        message = f"[{self.notify_label()}] {message}"

        entry = er.async_get(self.hass).async_get(target)
        platform = entry.platform if entry is not None else None

        try:
            if platform == "mobile_app":
                await self.hass.services.async_call(
                    "notify",
                    "send_message",
                    {
                        "message": message,
                        "entity_id": target,
                    },
                    blocking=False,
                )
            else:
                await self.hass.services.async_call(
                    "telegram_bot",
                    "send_message",
                    {
                        "message": message,
                        "parse_mode": "plain_text",
                        "entity_id": [target],
                    },
                    blocking=False,
                )
        except Exception:  # noqa: BLE001
            _LOGGER.warning("Invio notifica non riuscito", exc_info=True)

    @staticmethod
    def _is_recent(iso, minutes: int = 10) -> bool:
        """Evita notifiche tardive (per esempio dopo un riavvio di HA)."""
        try:
            moment = datetime.fromisoformat(str(iso))
        except (ValueError, TypeError):
            return False
        return abs((datetime.now(moment.tzinfo) - moment).total_seconds()) <= minutes * 60

    @staticmethod
    def _format_time(iso) -> str | None:
        try:
            return dt_util.as_local(datetime.fromisoformat(str(iso))).strftime("%H:%M")
        except (ValueError, TypeError):
            return None

    def _process_battery(self) -> None:
        """Avvisa una sola volta quando la batteria scende alla soglia."""
        try:
            level = float(self.device.battery)
            threshold = int(self.notify_setting("battery_threshold"))
        except (TypeError, ValueError):
            return

        sent = self.data.setdefault("notified", {})

        # Risalita oltre la soglia più l'isteresi: l'avviso si riarma.
        if level > threshold + BATTERY_HYSTERESIS:
            sent.pop("battery", None)
            return

        if level <= threshold and not sent.get("battery"):
            if self.notify_setting("battery_low"):
                sent["battery"] = True
                self.hass.async_create_task(
                    self.async_send_notification(
                        self.text(
                            "battery_low",
                            level=int(level),
                            threshold=threshold,
                        )
                    )
                )

    def _process_abnormal_state(self) -> None:
        """Notifica una sola volta quando compare un allarme d'acqua."""
        raw = self.device.valve_abnormal_state
        current = {
            part.strip() for part in str(raw or "").split(",") if part.strip()
        }
        previous = getattr(self, "_abnormal_active", None)
        self._abnormal_active = current

        # Il primo payload dopo l'avvio fa solo da riferimento: non si
        # notifica un allarme già in corso mentre HA era spento.
        if previous is None:
            return

        for condition in sorted(current - previous):
            entry = ALARM_CONDITIONS.get(condition)
            if entry is None:
                continue
            setting, message_key = entry
            if self.notify_setting(setting):
                self.hass.async_create_task(
                    self.async_send_notification(self.text(message_key))
                )

    def _process_notifications(self, payload: dict, previous_state) -> None:
        # Allarmi di mancanza e perdita d'acqua.
        if "valve_abnormal_state" in payload:
            self._process_abnormal_state()
        # Batteria scarica.
        if "battery" in payload:
            self._process_battery()
        # Valvola aperta/chiusa. Il primo payload dopo l'avvio serve solo
        # come riferimento: non si notifica un cambio avvenuto con HA spento.
        if "state" in payload:
            new_state = self.device.state
            if not getattr(self, "_valve_baseline_ready", False):
                self._valve_baseline_ready = True
            elif new_state != previous_state and new_state in ("ON", "OFF"):
                self.hass.async_create_task(self._async_notify_valve(new_state))

        if "irrigation_schedule_status" not in payload:
            return

        status = self.device.irrigation_schedule_status
        if not isinstance(status, dict):
            return

        phase = status.get("schedule_status")

        # Tipo dell'irrigazione in corso. Dopo la fine il device pubblica
        # "standby" con la PROSSIMA pianificata (sempre "automatic"): non
        # descrive l'irrigazione appena chiusa, quindi non lo uso.
        if phase in ("start", "running", "end"):
            self._last_active_type = status.get("schedule_type")

        # Inizio e fine delle irrigazioni pianificate (una volta sola per evento).
        if status.get("schedule_type") == "automatic":
            key = f"{status.get('start_time')}|{status.get('schedule_index')}"
            sent = self.data.setdefault("notified", {})

            if phase in ("start", "running") and sent.get("start") != key:
                sent["start"] = key
                if self.notify_setting("plan_start") and self._is_recent(
                    status.get("start_time")
                ):
                    self.hass.async_create_task(self._async_notify_plan_start(status))

            elif phase == "end" and sent.get("end") != key:
                sent["end"] = key
                event = build_event_from_status(status)
                if (
                    event is not None
                    and self.notify_setting("plan_end")
                    and self._is_recent(event.get("end_time"))
                ):
                    self.hass.async_create_task(self._async_notify_plan_end(event))

    def _cancel_warning(self) -> None:
        if self._warning_unsub is not None:
            self._warning_unsub()
        self._warning_unsub = None
        self._warning_key = None
        self._warning_fire = None

    @callback
    def _warning_fired(self, _now) -> None:
        """Il timer è scattato: ricalcolo e, se serve, invio."""
        self._warning_unsub = None
        self._warning_key = None
        self._warning_fire = None
        self._reschedule_warning()

    def _reschedule_warning(self) -> None:
        """Programma il preavviso per la prossima irrigazione calcolata dai piani.

        Idempotente: se prossima irrigazione e orario del timer non sono
        cambiati, non fa nulla. Se si è già dentro la finestra, invia subito.
        """
        if not self.notify_setting("plan_warning") or not self.notify_setting("target"):
            self._cancel_warning()
            return

        now = datetime.now().astimezone()
        run = next_event(
            self.data.get("irrigation_plans", {}), now, lang=self.language
        )

        if run is None:
            self._cancel_warning()
            return

        start = datetime.fromisoformat(run["start_time"])
        if start.tzinfo is None:
            start = start.replace(tzinfo=now.tzinfo)

        if start <= now:
            self._cancel_warning()
            return

        try:
            minutes = int(self.notify_setting("warning_minutes"))
        except (TypeError, ValueError):
            minutes = 15

        key = f"{run['start_time']}|{run['plan_index']}"
        sent = self.data.setdefault("notified", {})

        # Già avvisato per questa irrigazione (anche prima di un riavvio).
        if sent.get("warning") == key:
            self._cancel_warning()
            return

        fire = start - timedelta(minutes=minutes)

        if fire <= now:
            self._cancel_warning()
            sent["warning"] = key
            remaining = max(1, round((start - now).total_seconds() / 60))
            self.hass.async_create_task(
                self.async_send_notification(
                    self.text(
                        "plan_warning",
                        remaining=remaining,
                        unit=self.text(
                            "minute_one" if remaining == 1 else "minute_other"
                        ),
                        plan=self.text("plan_name", n=run["plan_index"]),
                        start=self._format_time(run["start_time"]),
                        expected=run["expected"],
                    )
                )
            )
            self.hass.async_create_task(self.async_save())
            return

        if (
            self._warning_unsub is not None
            and self._warning_key == key
            and self._warning_fire == fire
        ):
            return

        self._cancel_warning()
        self._warning_key = key
        self._warning_fire = fire
        self._warning_unsub = async_track_point_in_time(
            self.hass,
            self._warning_fired,
            fire,
        )
        _LOGGER.debug("Preavviso programmato per %s (%s)", fire, key)

    async def _async_notify_valve(self, new_state: str) -> None:
        opening = new_state == "ON"

        if not self.notify_setting("valve_open" if opening else "valve_close"):
            return

        # Capire se appartiene a un piano serve solo quando la notifica dei
        # piani per questo momento è accesa (per evitare il doppione).
        if self.notify_setting("plan_start" if opening else "plan_end"):
            if opening:
                # lo status "start" può arrivare in un messaggio separato
                await asyncio.sleep(3)
            if getattr(self, "_last_active_type", None) == "automatic":
                return

        await self.async_send_notification(
            self.text("valve_open" if opening else "valve_closed")
        )

    async def _async_notify_plan_start(self, status: dict) -> None:
        end = self._format_time(status.get("expected_end_time"))
        if end:
            await self.async_send_notification(
                self.text("plan_started_end", end=end)
            )
        else:
            await self.async_send_notification(self.text("plan_started"))

    async def _async_notify_plan_end(self, event: dict) -> None:
        start = datetime.fromisoformat(event["start_time"])
        end = datetime.fromisoformat(event["end_time"])
        minutes = max(1, round((end - start).total_seconds() / 60))
        unit = self.text("minute_one" if minutes == 1 else "minute_other")
        liters = event.get("amount_liters") or 0
        await self.async_send_notification(
            self.text(
                "plan_ended",
                liters=f"{liters:g}",
                minutes=minutes,
                unit=unit,
                start=self._format_time(event["start_time"]),
                end=self._format_time(event["end_time"]),
            )
        )

    async def async_save(
        self,
    ) -> None:
        """Save local storage."""

        await self.storage.save(
            self.data,
        )

    async def async_start(
        self,
    ) -> None:
        """Start MQTT listener."""

        _LOGGER.info(
            "Starting MQTT subscription: %s",
            self.topic_state,
        )

        self._unsubscribe = await async_subscribe(
            self.hass,
            self,
        )

        self._reschedule_warning()
        self._reschedule_rain_expiry()

        # Piani scritti prima di un riavvio e non ancora confermati.
        for key in list(self.data.get("plan_pending", {})):
            self._schedule_plan_confirmation(key)

    async def async_stop(
        self,
    ) -> None:
        """Stop MQTT listener."""

        self._cancel_manual_start()

        self._cancel_warning()

        if getattr(self, "_rain_unsub", None) is not None:
            self._rain_unsub()
            self._rain_unsub = None

        if hasattr(
            self,
            "_unsubscribe",
        ):
            self._unsubscribe()

        for key in list(self._plan_timers):
            self._cancel_plan_confirmation(key)
