"""Expose Zero countdowns as a Home Assistant state and attributes."""
import logging
from datetime import timedelta

import aiohttp
from homeassistant.components.sensor import SensorEntity
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity, DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from . import DOMAIN
from .client import BridgeError
from .transport import request

_LOGGER = logging.getLogger(__name__)


def duration_text(seconds):
    hours, minutes = divmod(seconds, 3600)
    minutes, seconds = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}"


def timer_state(payload, observed):
    """Project the ordered Zero countdowns into the Room Companion attributes."""
    entries = payload["timers"][:8]
    timers = []
    for timer in entries:
        duration = int(timer["duration"])
        remaining = int(timer["remaining"])
        end = observed + timedelta(seconds=remaining) if timer["active"] else None
        timers.append({
            "label": timer["name"][:80],
            "status": "active" if timer["active"] else "paused",
            "duration": duration_text(duration),
            "remaining": duration_text(remaining),
            "fire_time": end.timestamp() if end else None,
            "local_time_iso": end.isoformat() if end else None,
        })
    next_timer = entries[0] if entries else None
    return (
        timers[0]["status"] if timers else "idle",
        {
            "name": timers[0]["label"] if timers else "",
            "duration": int(next_timer["duration"]) if next_timer else 0,
            "remaining": int(next_timer["remaining"]) if next_timer else 0,
            "count": int(payload["count"]),
            "timers": timers,
        },
    )


async def async_setup_entry(hass, entry, async_add_entities):
    async def load():
        try:
            payload = await request(hass, entry.data, "GET", "/v1/voice/panel-timers")
            return timer_state(payload, dt_util.utcnow().replace(microsecond=0))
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
        return self.coordinator.data[0] if self.coordinator.data else None

    @property
    def extra_state_attributes(self):
        return self.coordinator.data[1] if self.coordinator.data else None

    @property
    def available(self):
        return super().available and self.coordinator.data is not None
