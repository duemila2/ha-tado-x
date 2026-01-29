"""Service platform for Tado X integration."""
import logging
from typing import Any, Dict, Optional
import re

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.helpers import config_validation as cv
from homeassistant.components.persistent_notification import async_create as pn_create

from .const import (
    DOMAIN,
    MIN_TEMPERATURE_OFFSET,
    MAX_TEMPERATURE_OFFSET,
)

_LOGGER = logging.getLogger(__name__)

# Service schema for setting temperature offset
SET_TEMPERATURE_OFFSET_SCHEMA = vol.Schema(
    {
        # New: allow calling with only entity_id and offset
        vol.Optional(ATTR_ENTITY_ID): vol.Any(cv.entity_id, cv.entity_ids),
        # Backwards compatibility: explicit identifiers still supported
        vol.Optional("home_id"): cv.positive_int,
        vol.Optional("device_id"): cv.string,  # Serial number
        vol.Required("offset"): vol.All(
            vol.Coerce(float),
            vol.Range(min=MIN_TEMPERATURE_OFFSET, max=MAX_TEMPERATURE_OFFSET)
        ),
    }
)

# Service schema for getting device information
GET_DEVICE_INFO_SCHEMA = vol.Schema(
    {
        vol.Required("home_id"): cv.positive_int,
    }
)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities=None,
) -> None:
    """Set up Tado X service entities."""
    # Get coordinator
    coordinator = hass.data[DOMAIN][config_entry.entry_id]
    serial_store: Store | None = None
    serial_cache: dict[str, str] = {}

    async def _ensure_serial_cache_loaded() -> None:
        nonlocal serial_store, serial_cache
        if serial_store is None:
            serial_store = Store(hass, 1, f"{DOMAIN}_serial_map")
            serial_cache = await serial_store.async_load() or {}

    async def _persist_serial_cache() -> None:
        if serial_store is not None:
            await serial_store.async_save(serial_cache)
    
    async def _try_common_tado_x_serials(coordinator, home_id: int, room_id: int) -> tuple[int, str] | None:
        """For now, return None as we need manual serial configuration."""
        _LOGGER.info("No cached device serial found for room %s, manual configuration required", room_id)
        return None
    
    async def handle_set_temperature_offset(call: ServiceCall) -> None:
        """Handle the set_temperature_offset service call."""
        offset = call.data["offset"]
        home_id: Optional[int] = call.data.get("home_id")
        device_id: Optional[str] = call.data.get("device_id") or call.data.get("device_serial")
        entity_id: Optional[str] = None
        
        # Extract entity_id from target section if provided
        target = call.data.get("target", {})
        if target and "entity_id" in target:
            raw_entity = target["entity_id"]
            if isinstance(raw_entity, list) and raw_entity:
                entity_id = raw_entity[0]
            elif isinstance(raw_entity, str):
                entity_id = raw_entity
        
        # Also check data section for backward compatibility
        if not entity_id:
            raw_entity = call.data.get(ATTR_ENTITY_ID)
            if isinstance(raw_entity, list) and raw_entity:
                entity_id = raw_entity[0]
            elif isinstance(raw_entity, str):
                entity_id = raw_entity
        
        try:
            await _ensure_serial_cache_loaded()
            # If not fully specified, resolve from entity
            if (home_id is None or not device_id) and entity_id:
                _LOGGER.info("Attempting to resolve identifiers for entity %s", entity_id)
                resolved = await _resolve_identifiers_from_entity(hass, coordinator, entity_id)
                if resolved:
                    home_id, device_id = resolved
                    _LOGGER.info("Successfully resolved home_id=%s, device_id=%s from entity", home_id, device_id)
                else:
                    _LOGGER.info("Could not resolve identifiers from entity, trying cache and fallbacks")
                    # Try cache using room ids from entity unique_id
                    room_ids = _extract_room_from_entity_id(hass, entity_id)
                    if room_ids:
                        rid_home, rid_room = room_ids
                        _LOGGER.info("Extracted room info: home=%s, room=%s", rid_home, rid_room)
                        cached = serial_cache.get(f"{rid_home}:{rid_room}")
                        if cached:
                            home_id, device_id = rid_home, cached
                            _LOGGER.info("Found cached device serial: %s", device_id)
                        else:
                            _LOGGER.info("No cached device serial found for room")
                            # Try generating common Tado X device serials for the room
                            home_id, device_id = await _try_common_tado_x_serials(coordinator, rid_home, rid_room)
            
            success = False
            if home_id is not None and device_id:
                success = await coordinator.async_set_temperature_offset(home_id, device_id, offset)
                # If we know room id from entity, cache the mapping
                if success and entity_id:
                    room_ids = _extract_room_from_entity_id(hass, entity_id)
                    if room_ids:
                        rid_home, rid_room = room_ids
                        serial_cache[f"{rid_home}:{rid_room}"] = device_id
                        await _persist_serial_cache()
            else:
                # Try room-based fallback if entity_id was provided and we could parse room id
                if entity_id:
                    room_ids = _extract_room_from_entity_id(hass, entity_id)
                    if room_ids:
                        rhid, rrid = room_ids
                        success = await coordinator.api.async_set_temperature_offset_by_room(rhid, rrid, offset)
                if not success:
                    raise ValueError("Missing identifiers: provide entity_id or both home_id and device_id")
            
            if success:
                _LOGGER.info(
                    "Successfully set temperature offset to %s for device %s in home %s",
                    offset, device_id, home_id
                )
            else:
                _LOGGER.error(
                    "Failed to set temperature offset for device %s in home %s",
                    device_id, home_id
                )
                
        except Exception as e:
            _LOGGER.error(
                "Error setting temperature offset for device %s in home %s: %s",
                device_id, home_id, e
            )

    async def _resolve_identifiers_from_entity(
        hass: HomeAssistant, coordinator, entity_id: str
    ) -> Optional[tuple[int, str]]:
        """Resolve (home_id, device_serial) from a temperature sensor entity id."""
        try:
            registry = er.async_get(hass)
            entry = registry.async_get(entity_id)
            if not entry:
                _LOGGER.error("Entity %s not found in registry", entity_id)
                return None
            unique_id = entry.unique_id or ""
            # unique id patterns: tado_x_<home>_room_<room>_temperature or zone
            m = re.match(r"tado_x_(\d+)_room_(\d+)_temperature", unique_id)
            if not m:
                _LOGGER.error("Entity %s is not a Tado room temperature sensor", entity_id)
                return None
            home_id = int(m.group(1))
            room_id = int(m.group(2))
            rooms = coordinator.data.get("rooms", {}).get(home_id, [])
            for room in rooms:
                rid = room.get("id") if room.get("id") is not None else room.get("roomId")
                if rid != room_id:
                    continue
                devices = room.get("devices", []) or room.get("roomDevices", []) or []
                # Prefer devices exposing temperatureOffset
                for dev in devices:
                    serial = dev.get("serialNumber") or dev.get("serialNo") or dev.get("serial")
                    if dev.get("temperatureOffset") is not None and serial:
                        return (home_id, serial)
                # Prefer valves (type starts with VA)
                for dev in devices:
                    dev_type = str(dev.get("type", ""))
                    serial = dev.get("serialNumber") or dev.get("serialNo") or dev.get("serial")
                    if dev_type.startswith("VA") and serial:
                        return (home_id, serial)
                # Fallback: first with serial
                for dev in devices:
                    serial = dev.get("serialNumber") or dev.get("serialNo") or dev.get("serial")
                    if serial:
                        return (home_id, serial)
            # Try to refresh rooms from API once
            try:
                fresh_rooms = await coordinator.api.async_get_rooms(home_id)
                if isinstance(fresh_rooms, list) and fresh_rooms:
                    coordinator.data.setdefault("rooms", {})[home_id] = fresh_rooms
                    for room in fresh_rooms:
                        rid = room.get("id") if room.get("id") is not None else room.get("roomId")
                        if rid != room_id:
                            continue
                        devices = room.get("devices", []) or room.get("roomDevices", []) or []
                        for dev in devices:
                            serial = dev.get("serialNumber") or dev.get("serialNo") or dev.get("serial")
                            if serial:
                                return (home_id, serial)
            except Exception as fresh_err:
                _LOGGER.debug("Rooms refresh failed while resolving identifiers: %s", fresh_err)
            # Fallback: ask roomsAndDevices listing and match by roomId (ignore 404 silently)
            try:
                rad = await coordinator.api.async_get_rooms_and_devices(home_id)
                if isinstance(rad, dict) and "rooms" in rad:
                    for room in rad["rooms"]:
                        if int(room.get("roomId", -1)) == room_id:
                            devices = room.get("devices", [])
                            for dev in devices:
                                serial = dev.get("serialNumber") or dev.get("serialNo") or dev.get("serial")
                                if serial:
                                    _LOGGER.info("Found device serial %s for room %s via roomsAndDevices", serial, room_id)
                                    return (home_id, serial)
            except Exception as rad_err:
                _LOGGER.debug("roomsAndDevices resolution failed or unsupported: %s", rad_err)

            # Last attempt: probe multiple endpoints dedicated to the room
            try:
                probed = await coordinator.api.async_try_get_room_devices(home_id, room_id)
                for dev in probed:
                    serial = dev.get("serialNumber") or dev.get("serialNo") or dev.get("serial")
                    if serial:
                        return (home_id, serial)
            except Exception as probe_err:
                _LOGGER.debug("Room devices probing failed: %s", probe_err)
            # Last resort: look for number entity unique_id pattern to extract serial
            for entry_id, ent in er.async_get(hass).entities.items():
                if ent.domain != "number":
                    continue
                if not ent.platform or ent.platform != DOMAIN:
                    continue
                uid = ent.unique_id or ""
                m2 = re.match(rf"tado_x_{home_id}_room_{room_id}_device_(.+)_offset", uid)
                if m2:
                    return (home_id, m2.group(1))
            _LOGGER.error("No suitable device found for entity %s (home %s room %s)", entity_id, home_id, room_id)
            return None
        except Exception as err:
            _LOGGER.error("Failed to resolve identifiers from entity %s: %s", entity_id, err)
            return None

    def _extract_room_from_entity_id(hass: HomeAssistant, entity_id: str) -> Optional[tuple[int, int]]:
        try:
            registry = er.async_get(hass)
            entry = registry.async_get(entity_id)
            if not entry:
                return None
            unique_id = entry.unique_id or ""
            m = re.match(r"tado_x_(\d+)_room_(\d+)_temperature", unique_id)
            if not m:
                return None
            return (int(m.group(1)), int(m.group(2)))
        except Exception:
            return None

    async def handle_get_device_info(call: ServiceCall) -> None:
        """Handle the get_device_info service call."""
        home_id = call.data["home_id"]
        
        try:
            # Get devices from rooms (Tado X) first
            rooms = coordinator.data.get("rooms", {}).get(home_id, [])
            devices = coordinator.data.get("devices", {}).get(home_id, [])
            
            device_info = []
            
            # Process room devices (Tado X)
            for room in rooms:
                room_devices = room.get("devices", [])
                for device in room_devices:
                    device_data = {
                        "serialNumber": device.get("serialNumber"),
                        "type": device.get("type"),
                        "firmwareVersion": device.get("firmwareVersion"),
                        "connection": device.get("connection", {}),
                        "mountingState": device.get("mountingState"),
                        "batteryState": device.get("batteryState"),
                        "childLockEnabled": device.get("childLockEnabled"),
                        "temperatureAsMeasured": device.get("temperatureAsMeasured"),
                        "temperatureOffset": device.get("temperatureOffset"),
                        "room_id": room.get("roomId"),
                        "room_name": room.get("roomName"),
                    }
                    
                    device_info.append(device_data)
            
            # Process traditional devices (fallback)
            for device in devices:
                device_data = {
                    "id": device.get("id"),
                    "deviceType": device.get("deviceType"),
                    "serialNo": device.get("serialNo"),
                    "shortSerialNo": device.get("shortSerialNo"),
                    "currentFwVersion": device.get("currentFwVersion"),
                    "connectionState": device.get("connectionState", {}),
                    "characteristics": device.get("characteristics", {}),
                }
                
                # Add temperature offset if available
                if "temperatureOffset" in device:
                    device_data["temperatureOffset"] = device["temperatureOffset"]
                
                device_info.append(device_data)
            
            # Store device info in hass data for access by other components
            hass.data.setdefault(f"{DOMAIN}_device_info", {})
            hass.data[f"{DOMAIN}_device_info"][home_id] = device_info
            
            _LOGGER.info("Retrieved device info for home %s: %s devices", home_id, len(device_info))
            
        except Exception as e:
            _LOGGER.error("Error getting device info for home %s: %s", home_id, e)

    # Register the services
    hass.services.async_register(
        DOMAIN,
        "set_temperature_offset",
        handle_set_temperature_offset,
        schema=SET_TEMPERATURE_OFFSET_SCHEMA,
    )
    
    hass.services.async_register(
        DOMAIN,
        "get_device_info",
        handle_get_device_info,
        schema=GET_DEVICE_INFO_SCHEMA,
    )

    async def handle_dump_rooms(call: ServiceCall) -> None:
        home_id = call.data["home_id"]
        room_filter = call.data.get("room_id")
        rooms = coordinator.data.get("rooms", {}).get(home_id, [])
        try:
            import json
            if room_filter is not None:
                rooms = [r for r in rooms if (r.get("id") or r.get("roomId")) == room_filter]
            payload = json.dumps(rooms, ensure_ascii=False, indent=2)
            _LOGGER.info("Rooms dump (home %s, room %s): %s", home_id, room_filter, payload)
            await pn_create(hass, f"Rooms JSON for home {home_id} room {room_filter}:\n<pre>{payload}</pre>", title="Tado X Rooms Dump")
        except Exception as err:
            _LOGGER.error("Failed to dump rooms: %s", err)

    hass.services.async_register(
        DOMAIN,
        "dump_rooms",
        handle_dump_rooms,
        schema=vol.Schema({
            vol.Required("home_id"): cv.positive_int,
            vol.Optional("room_id"): cv.positive_int,
        }),
    )

    async def handle_configure_device_serial(call: ServiceCall) -> None:
        """Handle the configure_device_serial service call."""
        entity_id: str = call.data["entity_id"]
        device_serial: str = call.data["device_serial"]
        
        try:
            await _ensure_serial_cache_loaded()
            
            # Extract room info from entity
            room_ids = _extract_room_from_entity_id(hass, entity_id)
            if not room_ids:
                _LOGGER.error("Could not extract room info from entity %s", entity_id)
                return
                
            home_id, room_id = room_ids
            cache_key = f"{home_id}:{room_id}"
            
            # Test if the device serial works
            try:
                result = await coordinator.api._make_request(
                    "GET", 
                    f"homes/{home_id}/roomsAndDevices/devices/{device_serial}?ngsw-bypass=true"
                )
                if result and result.get("serialNumber") == device_serial:
                    # Store in cache
                    serial_cache[cache_key] = device_serial
                    await _persist_serial_cache()
                    
                    _LOGGER.info("Configured device serial %s for entity %s (home %s, room %s)", 
                               device_serial, entity_id, home_id, room_id)
                    
                    await pn_create(hass,
                        f"Successfully configured device serial {device_serial} for entity {entity_id}",
                        title="Tado X Device Serial Configured"
                    )
                else:
                    _LOGGER.error("Device serial %s not found or invalid for home %s", device_serial, home_id)
                    await pn_create(hass,
                        f"Device serial {device_serial} not found or invalid for home {home_id}",
                        title="Tado X Device Serial Error"
                    )
            except Exception as e:
                _LOGGER.error("Error testing device serial %s: %s", device_serial, e)
                await pn_create(hass,
                    f"Error testing device serial {device_serial}: {e}",
                    title="Tado X Device Serial Error"
                )
                
        except Exception as e:
            _LOGGER.error("Error configuring device serial: %s", e)

    hass.services.async_register(
        DOMAIN,
        "configure_device_serial",
        handle_configure_device_serial,
        schema=vol.Schema({
            vol.Required("entity_id"): cv.entity_id,
            vol.Required("device_serial"): cv.string,
        }),
    )

    async def handle_debug_roomsanddevices(call: ServiceCall) -> None:
        """Handle the debug_roomsanddevices service call."""
        home_id: int = call.data["home_id"]
        
        try:
            # Get roomsAndDevices data directly
            rooms_and_devices = await coordinator.api.async_get_rooms_and_devices(home_id)
            
            _LOGGER.info("RoomsAndDevices debug for home %s: %s", home_id, rooms_and_devices)
            
            import json
            payload = json.dumps(rooms_and_devices, ensure_ascii=False, indent=2)
            await pn_create(hass, 
                f"RoomsAndDevices data for home {home_id}:\n<pre>{payload}</pre>", 
                title="Tado X RoomsAndDevices Debug"
            )
            
        except Exception as e:
            _LOGGER.error("Error getting roomsAndDevices for home %s: %s", home_id, e)
            await pn_create(hass,
                f"Error getting roomsAndDevices for home {home_id}: {e}",
                title="Tado X RoomsAndDevices Error"
            )

    hass.services.async_register(
        DOMAIN,
        "debug_roomsanddevices",
        handle_debug_roomsanddevices,
        schema=vol.Schema({
            vol.Required("home_id"): cv.positive_int,
        }),
    )

    async def handle_trigger_reauth(call: ServiceCall) -> None:
        """Handle the trigger_reauth service call."""
        try:
            _LOGGER.info("Manual reauthentication triggered by user")
            
            # Start the reauth flow
            hass.async_create_task(
                hass.config_entries.flow.async_init(
                    DOMAIN,
                    context={
                        "source": "reauth",
                        "entry_id": config_entry.entry_id,
                    },
                    data=config_entry.data,
                )
            )
            
            # Create a notification
            await pn_create(hass,
                "Flusso di ri-autenticazione avviato.\n\n"
                "Vai in **Impostazioni** → **Dispositivi e servizi** per completare la procedura.",
                title="Tado X - Riautenticazione Avviata"
            )
            
            _LOGGER.info("Reauthentication flow started successfully")
            
        except Exception as e:
            _LOGGER.error("Error triggering reauthentication: %s", e)
            await pn_create(hass,
                f"Errore durante l'avvio della ri-autenticazione: {e}",
                title="Tado X - Errore Riautenticazione"
            )

    hass.services.async_register(
        DOMAIN,
        "trigger_reauth",
        handle_trigger_reauth,
        schema=vol.Schema({}),
    )

    _LOGGER.info("Tado X services registered successfully")
