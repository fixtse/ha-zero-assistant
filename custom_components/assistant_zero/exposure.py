"""Discover and control entities using Assist's effective exposure policy."""
import re

import voluptuous as vol
from homeassistant.auth.permissions.const import POLICY_CONTROL, POLICY_READ
from homeassistant.components import websocket_api
from homeassistant.components.homeassistant.exposed_entities import async_should_expose, async_set_assistant_option
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar, device_registry as dr, entity_registry as er
from homeassistant.helpers.service import async_get_all_descriptions

ENTITY = re.compile(r"^[a-z_]+\.[a-z0-9_]+$")
SERVICE = re.compile(r"^[a-z_]+\.[a-z0-9_]+$")
BROAD_TARGETS = {"area_id", "device_id", "floor_id", "label_id", "target"}
NOTIFICATION_DOMAINS = {"notify", "assist_satellite", "media_player", "tts", "panel"}
PANEL_ID = re.compile(r"^panel\.([a-f0-9]{32})$")
DEVICE_ID = re.compile(r"^[a-f0-9]{32}$")


def is_admin(user):
    return user is not None and user.is_admin and user.is_active and not user.system_generated


async def panel_notification_devices(hass, user):
    """Ask Room Companion which of its configured devices accept messages."""
    if (not is_admin(user)
            or not hass.services.has_service("room_companion", "notification_devices")):
        return set()
    result = await hass.services.async_call(
        "room_companion", "notification_devices", {},
        blocking=True, return_response=True, context=Context(user_id=user.id),
    )
    return {device_id for device_id in (result or {}).get("device_ids", [])
            if isinstance(device_id, str) and DEVICE_ID.fullmatch(device_id)}



def permitted(hass, user, entity_id, policy=POLICY_READ):
    return (user is not None and user.is_active and not user.system_generated
            and hass.states.get(entity_id) is not None
            and async_should_expose(hass, "conversation", entity_id)
            and user.permissions.check_entity(entity_id, policy))


def entity_ids(data):
    raw = data.get("entity_id")
    if isinstance(raw, str):
        raw = [item.strip() for item in raw.split(",")]
    if (not isinstance(raw, list) or not raw or len(raw) > 100
            or any(not isinstance(item, str) or not ENTITY.fullmatch(item) for item in raw)):
        raise ValueError("Use explicit entity IDs exposed to Assist")
    return list(dict.fromkeys(raw))


def check_references(hass, user, value):
    """Do not let secondary entity fields or broad targets bypass exposure checks."""
    if isinstance(value, dict):
        if BROAD_TARGETS.intersection(value):
            raise ValueError("Use explicit entity IDs, not area/device/floor/label targets")
        for item in value.values():
            check_references(hass, user, item)
    elif isinstance(value, list):
        for item in value:
            check_references(hass, user, item)
    elif isinstance(value, str):
        for item in value.split(","):
            if ENTITY.fullmatch(item.strip()) and not permitted(hass, user, item.strip(), POLICY_CONTROL):
                raise ValueError("Entity is not exposed to Assist or is not permitted")


def service_targets(hass, user, service, description, data):
    domain, name = service.split(".", 1)
    # A named script is itself an exposed capability. Its inputs belong to that script.
    script = service if domain == "script" and name not in {"turn_on", "turn_off", "toggle", "reload"} else None
    if script:
        if not permitted(hass, user, script, POLICY_CONTROL):
            raise ValueError("Script is not exposed to Assist or is not permitted")
        return data
    if "target" not in description or (domain == "homeassistant" and name not in {"turn_on", "turn_off", "toggle"}):
        raise ValueError("Service requires an exposed entity target")
    ids = entity_ids(data)
    for entity_id in ids:
        if not permitted(hass, user, entity_id, POLICY_CONTROL):
            raise ValueError("Entity is not exposed to Assist or is not permitted")
        if domain != "homeassistant" and entity_id.split(".", 1)[0] != domain:
            raise ValueError("Service domain must match its exposed entity targets")
    check_references(hass, user, data)
    return {**data, "entity_id": ids}


async def exposed_services(hass, user):
    descriptions = await async_get_all_descriptions(hass)
    domains = {state.domain for state in hass.states.async_all()
               if permitted(hass, user, state.entity_id, POLICY_CONTROL)}
    items = []
    for domain, services in descriptions.items():
        if domain not in domains and domain != "homeassistant":
            continue
        for name, description in services.items():
            service = f"{domain}.{name}"
            if domain == "script" and name not in {"turn_on", "turn_off", "toggle", "reload"}:
                if permitted(hass, user, service, POLICY_CONTROL):
                    items.append({"service": service, "description": description})
            elif "target" in description and domains and (domain != "homeassistant" or name in {"turn_on", "turn_off", "toggle"}):
                items.append({"service": service, "description": description})
    return sorted(items, key=lambda item: item["service"])


@websocket_api.websocket_command({
    vol.Required("type"): "assistant_zero/assist/entities",
    vol.Optional("search", default=""): vol.All(str, vol.Length(max=200)),
    vol.Optional("domain"): vol.All(str, vol.Length(max=64), vol.Match(r"^[a-z_]+$")),
    vol.Optional("area"): vol.All(str, vol.Length(min=1, max=200)),
    vol.Optional("state"): vol.All(str, vol.Length(min=1, max=255)),
    vol.Optional("offset", default=0): vol.All(int, vol.Range(min=0)),
    vol.Optional("limit", default=20): vol.All(int, vol.Range(min=1, max=50)),
})
@websocket_api.async_response
async def _entities(hass, connection, msg):
    search = msg["search"].casefold()
    domain = msg.get("domain")
    state_filter = msg.get("state")
    area_filter = msg.get("area", "").casefold()
    entities, devices, areas = er.async_get(hass), dr.async_get(hass), ar.async_get(hass)
    items = []
    for state in hass.states.async_all(domain):
        if state_filter is not None and state.state != state_filter:
            continue
        if search not in (state.entity_id + " " + state.name).casefold():
            continue
        if not permitted(hass, connection.user, state.entity_id):
            continue
        entry = entities.async_get(state.entity_id)
        device = devices.async_get(entry.device_id) if entry and entry.device_id else None
        area_id = (entry.area_id if entry else None) or (device.area_id if device else None)
        area = areas.async_get_area(area_id) if area_id else None
        if area_filter and not (area and area_filter in {area.id.casefold(), area.name.casefold()}):
            continue
        items.append({"entity_id": state.entity_id, "name": state.name[:200],
                      "state": state.state, "area": area.name[:200] if area else None})
    items.sort(key=lambda item: item["entity_id"])
    offset, limit = msg["offset"], msg["limit"]
    connection.send_result(msg["id"], {"items": items[offset:offset + limit], "total": len(items),
                                      "next_offset": offset + limit if offset + limit < len(items) else None})


@websocket_api.websocket_command({
    vol.Required("type"): "assistant_zero/assist/notification_destinations",
    vol.Optional("search", default=""): vol.All(str, vol.Length(max=200)),
    vol.Optional("domains", default=list(sorted(NOTIFICATION_DOMAINS))): [vol.In(NOTIFICATION_DOMAINS)],
    vol.Optional("assignment", default=False): bool,
    vol.Optional("offset", default=0): vol.All(int, vol.Range(min=0)),
    vol.Optional("limit", default=20): vol.All(int, vol.Range(min=1, max=50)),
})
@websocket_api.async_response
async def _notification_destinations(hass, connection, msg):
    entities, devices, areas = er.async_get(hass), dr.async_get(hass), ar.async_get(hass)
    search = msg["search"].casefold().strip()
    user = connection.user
    assign = msg.get("assignment", False) and is_admin(user)
    items = []
    panels = await panel_notification_devices(hass, user) if "panel" in msg["domains"] else set()
    domains = set(msg["domains"]) - {"panel"}
    for state in hass.states.async_all(domains) if domains else ():
        if not (permitted(hass, user, state.entity_id, POLICY_CONTROL)
                or (assign and user.permissions.check_entity(state.entity_id, POLICY_CONTROL))):
            continue
        entry = entities.async_get(state.entity_id)
        device = devices.async_get(entry.device_id) if entry and entry.device_id else None
        if entry and entry.platform == "room_companion" and device and device.id in panels:
            continue
        area_id = (entry.area_id if entry else None) or (device.area_id if device else None)
        area = areas.async_get_area(area_id) if area_id else None
        item = {"id": state.entity_id, "name": str(state.name)[:200],
                "device": ((device.name_by_user or device.name or "")[:200] if device else ""),
                "room": (area.name[:200] if area else "")}
        if any(search in value.casefold() for value in item.values()):
            items.append(item)
    for device_id in panels:
        device = devices.async_get(device_id)
        if device is None:
            continue
        name = (device.name_by_user or device.name or device_id)[:200]
        area = areas.async_get_area(device.area_id) if device.area_id else None
        item = {"id": f"panel.{device_id}", "device_id": device_id, "name": name,
                "device": name, "room": area.name[:200] if area else ""}
        if any(search in value.casefold() for value in item.values()):
            items.append(item)
    items.sort(key=lambda item: (item["room"].casefold(), item["name"].casefold(), item["id"]))
    offset, limit = msg["offset"], msg["limit"]
    connection.send_result(msg["id"], {"items": items[offset:offset + limit], "total": len(items),
                                      "next_offset": offset + limit if offset + limit < len(items) else None})


@websocket_api.websocket_command({
    vol.Required("type"): "assistant_zero/assist/send_notification",
    vol.Exclusive("entity_id", "destination"): vol.Match(r"^(notify|assist_satellite|media_player)\.[a-z0-9_]+$"),
    vol.Exclusive("device_id", "destination"): vol.Match(DEVICE_ID),
    vol.Optional("tts_entity_id"): vol.Match(r"^tts\.[a-z0-9_]+$"),
    vol.Required("message"): vol.All(str, vol.Length(min=1, max=4000)),
})
@websocket_api.async_response
async def _send_notification(hass, connection, msg):
    target = msg.get("entity_id")
    device_id = msg.get("device_id")
    tts = msg.get("tts_entity_id")
    message = msg["message"]
    if device_id and not target and not tts and device_id in await panel_notification_devices(hass, connection.user):
        service = ("room_companion", "show_message", {"device_id": device_id, "message": message})
    elif (target and not device_id and (target.startswith("media_player.") == bool(tts))
          and all(permitted(hass, connection.user, entity, POLICY_CONTROL)
                  for entity in ([target, tts] if tts else [target]))):
        domain = target.split(".", 1)[0]
        if tts:
            service = ("tts", "speak", {"entity_id": tts, "media_player_entity_id": target,
                                        "message": message, "cache": False})
        else:
            service = (domain, "send_message" if domain == "notify" else "announce",
                       {"entity_id": target, "message": message})
    else:
        connection.send_error(msg["id"], "not_exposed", "Notification destination is unavailable or not permitted")
        return
    try:
        await hass.services.async_call(*service, blocking=True, context=Context(user_id=connection.user.id))
    except (ValueError, vol.Invalid, HomeAssistantError):
        connection.send_error(msg["id"], "notification_failed", "Notification rejected or completion uncertain")
        return
    connection.send_result(msg["id"], {"accepted": True})


@websocket_api.websocket_command({
    vol.Required("type"): "assistant_zero/assist/entity",
    vol.Required("entity_id"): vol.Match(ENTITY),
})
@websocket_api.async_response
async def _entity(hass, connection, msg):
    entity_id = msg["entity_id"]
    if not permitted(hass, connection.user, entity_id):
        connection.send_error(msg["id"], "not_exposed", "Entity is not exposed to Assist or is not permitted")
        return
    state = hass.states.get(entity_id)
    connection.send_result(msg["id"], {"entity_id": entity_id, "state": state.state,
                                      "attributes": dict(state.attributes), "last_updated": state.last_updated.isoformat()})


@websocket_api.websocket_command({
    vol.Required("type"): "assistant_zero/assist/services",
    vol.Optional("search", default=""): vol.All(str, vol.Length(max=200)),
    vol.Optional("offset", default=0): vol.All(int, vol.Range(min=0)),
    vol.Optional("limit", default=10): vol.All(int, vol.Range(min=1, max=20)),
})
@websocket_api.async_response
async def _services(hass, connection, msg):
    items = [item for item in await exposed_services(hass, connection.user) if msg["search"].lower() in item["service"]]
    offset, limit = msg["offset"], msg["limit"]
    connection.send_result(msg["id"], {"items": items[offset:offset + limit], "total": len(items),
                                      "next_offset": offset + limit if offset + limit < len(items) else None})


@websocket_api.websocket_command({
    vol.Required("type"): "assistant_zero/assist/call",
    vol.Required("service"): vol.Match(SERVICE),
    vol.Required("data"): dict,
})
@websocket_api.async_response
async def _call(hass, connection, msg):
    try:
        domain, name = msg["service"].split(".", 1)
        descriptions = await async_get_all_descriptions(hass)
        description = descriptions.get(domain, {}).get(name)
        if description is None or not hass.services.has_service(domain, name):
            raise ValueError("Service is unavailable")
        # No awaits between the final exposure check and dispatch, and no retry on failure.
        data = service_targets(hass, connection.user, msg["service"], description, msg["data"])
        await hass.services.async_call(domain, name, data, blocking=True,
                                       context=Context(user_id=connection.user.id),
                                       return_response=bool(description.get("response")))
        connection.send_result(msg["id"], {"accepted": True, "service": msg["service"]})
    except (ValueError, vol.Invalid, HomeAssistantError):
        connection.send_error(msg["id"], "assist_action_failed", "Action rejected or completion uncertain; inspect before retrying")


@websocket_api.websocket_command({
    vol.Required("type"): "assistant_zero/assist/check",
    vol.Required("entity_ids"): vol.All([vol.Match(ENTITY)], vol.Length(min=1, max=100)),
    vol.Optional("control", default=False): bool,
    vol.Optional("assignment", default=False): bool,
})
@websocket_api.async_response
async def _check(hass, connection, msg):
    policy = POLICY_CONTROL if msg["control"] else POLICY_READ
    connection.send_result(msg["id"], [entity_id for entity_id in dict.fromkeys(msg["entity_ids"])
                                      if permitted(hass, connection.user, entity_id, policy)
                                      or (msg.get("assignment", False) and not msg["control"] and connection.user is not None
                                          and connection.user.is_admin and connection.user.is_active and not connection.user.system_generated
                                          and re.fullmatch(r"(person|device_tracker|sensor)\.[a-z0-9_]+", entity_id)
                                          and hass.states.get(entity_id) is not None
                                          and connection.user.permissions.check_entity(entity_id, POLICY_READ))])


@websocket_api.websocket_command({
    vol.Required("type"): "assistant_zero/assist/expose_locations",
    vol.Required("entity_ids"): vol.All([vol.Match(r"^(person|device_tracker|sensor)\.[a-z0-9_]+$")], vol.Length(min=1, max=20)),
    vol.Optional("confirmed", default=False): bool,
})
@websocket_api.async_response
async def _expose_locations(hass, connection, msg):
    user = connection.user
    ids = list(dict.fromkeys(msg["entity_ids"]))
    if (user is None or not user.is_active or user.system_generated
            or any(hass.states.get(entity) is None or not user.permissions.check_entity(entity, POLICY_READ) for entity in ids)):
        connection.send_error(msg["id"], "location_unavailable", "Location entities are unavailable or not readable by this user")
        return
    hidden = [entity for entity in ids if not async_should_expose(hass, "conversation", entity)]
    if not hidden:
        connection.send_result(msg["id"], {"exposed": []})
        return
    if not user.is_admin:
        connection.send_error(msg["id"], "admin_required", "Ask a Home Assistant administrator to expose these entities to Assist")
        return
    if not msg["confirmed"]:
        connection.send_result(msg["id"], {"confirmationRequired": hidden})
        return
    # Synchronous native policy updates, once, after explicit global-exposure confirmation.
    for entity in hidden:
        async_set_assistant_option(hass, "conversation", entity, "should_expose", True)
    connection.send_result(msg["id"], {"exposed": hidden})


@websocket_api.websocket_command({
    vol.Required("type"): "assistant_zero/assist/expose_notification_destinations",
    vol.Required("entity_ids"): vol.All(
        [vol.Any(vol.Match(r"^(notify|assist_satellite|media_player|tts)\.[a-z0-9_]+$"), vol.Match(PANEL_ID))],
        vol.Length(min=1, max=20),
    ),
    vol.Optional("confirmed", default=False): bool,
})
@websocket_api.async_response
async def _expose_notification_destinations(hass, connection, msg):
    user = connection.user
    ids = list(dict.fromkeys(msg["entity_ids"]))
    panels = {item for item in ids if PANEL_ID.fullmatch(item)}
    if panels:
        available = await panel_notification_devices(hass, user)
        if any(item.removeprefix("panel.") not in available for item in panels):
            connection.send_error(msg["id"], "destination_unavailable", "Room Companion panel is unavailable or not permitted")
            return
    entities = [item for item in ids if item not in panels]
    if (user is None or not user.is_active or user.system_generated
            or any(hass.states.get(entity) is None or not user.permissions.check_entity(entity, POLICY_CONTROL) for entity in entities)):
        connection.send_error(msg["id"], "destination_unavailable", "Notification destination is unavailable or not permitted for this user")
        return
    hidden = [entity for entity in entities if not async_should_expose(hass, "conversation", entity)]
    if not hidden:
        connection.send_result(msg["id"], {"exposed": []})
        return
    if not user.is_admin:
        connection.send_error(msg["id"], "admin_required", "Ask a Home Assistant administrator to expose these entities to Assist")
        return
    if not msg["confirmed"]:
        connection.send_result(msg["id"], {"confirmationRequired": hidden})
        return
    for entity in hidden:
        async_set_assistant_option(hass, "conversation", entity, "should_expose", True)
    connection.send_result(msg["id"], {"exposed": hidden})


def async_setup_exposure(hass):
    for command in (_entities, _entity, _services, _call, _check, _expose_locations,
                    _expose_notification_destinations, _notification_destinations, _send_notification):
        websocket_api.async_register_command(hass, command)
