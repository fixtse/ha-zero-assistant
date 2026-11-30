"""Expose Zero's running countdowns to Room Companion as onx.timer.v1."""
import json
import logging
from datetime import timedelta

import aiohttp
from homeassistant.components.sensor import SensorEntity
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity, DataUpdateCoordinator, UpdateFailed

from . import DOMAIN
from .client import BridgeError
from .transport import request

_LOGGER = logging.getLogger(__name__)
_MAX_STATE_BYTES = 255


def timer_state(payload):
    """Encode the next timer and as many entries as the HA state limit permits."""
    entries = [
        ["Zero · " + timer["name"][:40], int(timer["duration"]), int(timer["remaining"]), int(timer["active"])]
        for timer in payload["timers"][:8]
    ]
    next_timer = entries[0] if entries else None
    snapshot = {
        "schema": "onx.timer.v1",
        "state": ("active" if next_timer[3] else "paused") if next_timer else "idle",
        "name": next_timer[0] if next_timer else "",
        "duration": next_timer[1] if next_timer else 0,
        "remaining": next_timer[2] if next_timer else 0,
        "count": int(payload["count"]),
        "timers": [],
    }
    def encode():
        return json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))

    if len(encode().encode()) > _MAX_STATE_BYTES:
        snapshot["name"] = "Zero"
    for row in entries:
        snapshot["timers"].append(row)
        if len(encode().encode()) <= _MAX_STATE_BYTES:
            continue
        row[0] = "Zero"
        if len(encode().encode()) <= _MAX_STATE_BYTES:
            continue
        snapshot["timers"].pop()
        break
    return encode()


async def async_setup_entry(hass, entry, async_add_entities):
    async def load():
        try:
            return timer_state(await request(hass, entry.data, "GET", "/v1/voice/panel-timers"))
        except (BridgeError, TimeoutError, aiohttp.ClientError, KeyError, TypeError, ValueError) as error:
            raise UpdateFailed("Cannot read Zero countdowns") from error

    coordinator = DataUpdateCoordinator(
        hass, _LOGGER, config_entry=entry, name="Zero timers", update_method=load,
        update_interval=timedelta(seconds=2), always_update=False,
    )
    async_add_entities([ZeroTimers(coordinator, entry)])
    entry.async_create_background_task(hass, coordinator.async_refresh(), "Read Zero countdowns")


class ZeroTimers(CoordinatorEntity, SensorEntity):
    _attr_has_entity_name = True
    _attr_name = "Timers"
    _attr_icon = "mdi:timer-outline"
    _attr_should_poll = False

    def __init__(self, coordinator, entry):
        super().__init__(coordinator)
        self._attr_unique_id = entry.entry_id + "_timers"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, DOMAIN)},
            name="Zero",
            entry_type=DeviceEntryType.SERVICE,
            configuration_url=entry.data["url"].rstrip("/") + "/admin",
        )

    @property
    def native_value(self):
        return self.coordinator.data

    @property
    def available(self):
        return super().available and self.coordinator.data is not None
