"""Expose opted-in Zero profiles as individually selectable timer feeds."""
import logging
import re
from datetime import timedelta

import aiohttp
import voluptuous as vol
from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.components.sensor import SensorEntity
from homeassistant.exceptions import HomeAssistantError, Unauthorized
from homeassistant.helpers import config_validation as cv, entity_registry as er
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity, DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from . import DOMAIN
from .client import BridgeError
from .transport import request

_LOGGER = logging.getLogger(__name__)
TIMER_ENTITIES = "assistant_zero_timer_entities"
BRIDGE_ERRORS = (BridgeError, TimeoutError, aiohttp.ClientError, KeyError, TypeError, ValueError)


def duration_text(seconds):
    hours, minutes = divmod(seconds, 3600)
    minutes, seconds = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}"


def timer_state(profile):
    """Project Zero deadlines into the Room Companion timer attributes."""
    timers = []
    entries = profile["timers"][:8]
    for timer in entries:
        end = dt_util.parse_datetime(timer["deadline"]) if timer["deadline"] else None
        timers.append({
            "timer_id": timer["id"],
            "label": timer["name"][:80],
            "status": "active" if end else "paused",
            "duration": duration_text(timer["duration"]),
            "remaining": duration_text(timer["remaining"]),
            "fire_time": end.timestamp() if end else None,
            "local_time_iso": end.isoformat() if end else None,
        })
    return (
        timers[0]["status"] if timers else "idle",
        {
            "name": timers[0]["label"] if timers else "",
            "duration": entries[0]["duration"] if entries else 0,
            "remaining": entries[0]["remaining"] if entries else 0,
            "count": profile["count"],
            "timers": timers,
        },
    )


def async_setup_timer_control(hass):
    entities = hass.data.setdefault(TIMER_ENTITIES, {})

    async def control(call):
        entity_id = call.data["entity_id"]
        registered = er.async_get(hass).async_get(entity_id)
        entity = entities.get(registered.unique_id) if registered and registered.platform == DOMAIN else None
        if call.context.user_id:
            user = await hass.auth.async_get_user(call.context.user_id)
            if not user or not user.permissions.check_entity(entity_id, POLICY_CONTROL):
                raise Unauthorized(context=call.context, entity_id=entity_id, permission=POLICY_CONTROL)
        if not entity or not entity.available:
            raise HomeAssistantError("Zero timer feed unavailable")
        timer_id = call.data["timer_id"]
        if not any(timer["timer_id"] == timer_id for timer in entity.extra_state_attributes["timers"]):
            raise HomeAssistantError("Timer unavailable in this Zero feed")
        try:
            await request(hass, entity.entry.data, "POST", "/v1/voice/panel-timers", {
                "profile_id": entity.profile_id,
                "timer_id": timer_id,
                "action": call.data["action"],
            })
        except BRIDGE_ERRORS as error:
            raise HomeAssistantError("Zero could not apply the timer action") from error
        await entity.coordinator.async_request_refresh()

    hass.services.async_register(DOMAIN, "control_timer", control, schema=vol.Schema({
        vol.Required("entity_id"): cv.entity_domain("sensor"),
        vol.Required("timer_id"): vol.All(cv.string, vol.Match(r"^[a-f0-9-]{36}$")),
        vol.Required("action"): vol.In(("pause", "resume", "cancel", "add_minute")),
    }))


async def async_setup_entry(hass, entry, async_add_entities):
    registry = er.async_get(hass)
    legacy_id = registry.async_get_entity_id("sensor", DOMAIN, entry.entry_id + "_timers")
    if legacy_id:
        registry.async_remove(legacy_id)

    async def load():
        profiles = {}
        offset = 0
        try:
            while True:
                payload = await request(hass, entry.data, "GET", f"/v1/voice/panel-timers?offset={offset}&limit=25")
                for profile in payload["profiles"]:
                    profile_id = profile["id"]
                    if not re.fullmatch(r"[a-f0-9]{64}", profile_id):
                        raise ValueError("Invalid Zero timer profile")
                    profiles[profile_id] = (profile["name"], *timer_state(profile))
                next_offset = payload["next_offset"]
                if next_offset is None:
                    return profiles
                if next_offset != offset + 25 or next_offset > 1_000_000:
                    raise ValueError("Invalid Zero timer feed page")
                offset = next_offset
        except BRIDGE_ERRORS as error:
            raise UpdateFailed("Cannot read Zero countdowns") from error

    coordinator = DataUpdateCoordinator(
        hass, _LOGGER, config_entry=entry, name="Zero timer profiles", update_method=load,
        update_interval=timedelta(seconds=2), always_update=False,
    )
    added = set()

    def discover():
        missing = (coordinator.data or {}).keys() - added
        added.update(missing)
        async_add_entities([ZeroTimers(coordinator, entry, key) for key in sorted(missing)])

    entry.async_on_unload(coordinator.async_add_listener(discover))
    entry.async_create_background_task(hass, coordinator.async_refresh(), "Read Zero timer profiles")


class ZeroTimers(CoordinatorEntity, SensorEntity):
    _attr_has_entity_name = True
    _attr_icon = "mdi:timer-outline"

    def __init__(self, coordinator, entry, profile_id):
        super().__init__(coordinator)
        self.entry = entry
        self.profile_id = profile_id
        self._attr_unique_id = f"{entry.entry_id}_profile_timers_{profile_id}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, DOMAIN)},
            name="Zero",
            entry_type=DeviceEntryType.SERVICE,
            configuration_url=entry.data["url"].rstrip("/") + "/admin",
        )
        self._attr_name = f"{coordinator.data[profile_id][0]} timers"

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        entities = self.hass.data[TIMER_ENTITIES]
        entities[self.unique_id] = self
        self.async_on_remove(lambda: entities.pop(self.unique_id, None))

    @property
    def profile(self):
        return (self.coordinator.data or {}).get(self.profile_id)

    @property
    def native_value(self):
        return self.profile[1] if self.profile else None

    @property
    def extra_state_attributes(self):
        return self.profile[2] if self.profile else None

    @property
    def available(self):
        return super().available and self.profile is not None
