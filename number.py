"""Number platform for Tado X integration."""
import logging
from typing import Any, Dict, Optional

from homeassistant.components.number import NumberEntity, NumberDeviceClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.helpers.device_registry import DeviceInfo

from .const import DOMAIN, MIN_TEMPERATURE_OFFSET, MAX_TEMPERATURE_OFFSET

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Tado X number entities."""
    coordinator = hass.data[DOMAIN][config_entry.entry_id]
    
    _LOGGER.info("Setting up Tado X number entities")
    _LOGGER.info("Coordinator data: %s", coordinator.data)
    
    entities = []
    
    # Create temperature offset number entities for each room (Tado X)
    # If data is not available yet, create entities anyway - they will update when data arrives
    rooms_data = coordinator.data.get("rooms", {}) if coordinator.data else {}
    _LOGGER.info("Rooms data: %s", rooms_data)
    
    # Only create entities if we have real room data
    if not rooms_data:
        _LOGGER.info("No rooms data available yet, entities will be created when data arrives")
        async_add_entities([])
        return
    
    for home_id, rooms in rooms_data.items():
        for room in rooms:
            room_id = room["id"]
            room_name = room["name"]
            
            # Check if room has devices
            if "devices" in room and room["devices"]:
                for device in room["devices"]:
                    device_id = device.get("serialNumber")
                    if device_id:
                        entities.append(
                            TadoTemperatureOffsetNumber(
                                coordinator=coordinator,
                                home_id=home_id,
                                room_id=room_id,
                                room_name=room_name,
                                device_id=device_id,
                            )
                        )
    
    _LOGGER.info("Created %d number entities", len(entities))
    async_add_entities(entities)


class TadoTemperatureOffsetNumber(CoordinatorEntity, NumberEntity):
    """Representation of a Tado temperature offset number entity."""

    def __init__(
        self,
        coordinator,
        home_id: int,
        room_id: Optional[int] = None,
        room_name: Optional[str] = None,
        zone_id: Optional[int] = None,
        zone_name: Optional[str] = None,
        device_id: Optional[str] = None,
    ) -> None:
        """Initialize the number entity."""
        super().__init__(coordinator)
        self._home_id = home_id
        self._room_id = room_id
        self._room_name = room_name
        self._zone_id = zone_id
        self._zone_name = zone_name
        self._device_id = device_id
        
        # Use room or zone data
        if room_name:
            self._attr_name = f"Tado {room_name} Temperature Offset"
            self._attr_unique_id = f"tado_x_{home_id}_room_{room_id}_device_{device_id}_offset"
        else:
            self._attr_name = f"Tado {zone_name} Temperature Offset"
            self._attr_unique_id = f"tado_x_{home_id}_zone_{zone_id}_device_{device_id}_offset"
            
        self._attr_device_class = NumberDeviceClass.TEMPERATURE
        self._attr_native_min_value = MIN_TEMPERATURE_OFFSET
        self._attr_native_max_value = MAX_TEMPERATURE_OFFSET
        self._attr_native_step = 0.1
        self._attr_native_unit_of_measurement = "°C"

    @property
    def device_info(self) -> DeviceInfo:
        if self._room_id:
            return DeviceInfo(
                identifiers={(DOMAIN, f"room_{self._home_id}_{self._room_id}")},
                manufacturer="tado°",
                name=f"Tado {self._room_name}",
                model="Tado X Valve",
            )
        return DeviceInfo(
            identifiers={(DOMAIN, f"zone_{self._home_id}_{self._zone_id}")},
            manufacturer="tado°",
            name=f"Tado {self._zone_name}",
            model="Tado Zone",
        )

    @property
    def native_value(self) -> Optional[float]:
        """Return the current temperature offset value."""
        # Try to get offset from room data first (Tado X)
        if self._room_id:
            rooms = self.coordinator.data.get("rooms", {}).get(self._home_id, [])
            for room in rooms:
                if room["id"] == self._room_id:
                    devices = room.get("devices", [])
                    for device in devices:
                        # Tado X device id is serialNumber
                        if device.get("serialNumber") == self._device_id:
                            # Offset can be under temperatureOffset or nested currentOffset/value
                            offset = device.get("temperatureOffset")
                            if offset is None:
                                offset_info = device.get("offset") or device.get("currentOffset")
                                if isinstance(offset_info, dict):
                                    offset = offset_info.get("value")
                            return offset
                    break
        
        # Fallback to zone data (traditional Tado)
        elif self._zone_id:
            devices = self.coordinator.data.get("devices", {}).get(self._home_id, [])
            for device in devices:
                if device.get("id") == self._device_id:
                    return device.get("temperatureOffset", 0.0)
        
        return 0.0

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        """Return additional state attributes."""
        attributes = {
            "home_id": self._home_id,
            "device_id": self._device_id,
        }
        
        # Add room or zone specific attributes
        if self._room_id:
            attributes.update({
                "room_id": self._room_id,
                "room_name": self._room_name,
            })
        else:
            attributes.update({
                "zone_id": self._zone_id,
                "zone_name": self._zone_name,
            })
        
        return attributes

    async def async_set_native_value(self, value: float) -> None:
        """Set the temperature offset value."""
        try:
            success = await self.coordinator.async_set_temperature_offset(
                self._home_id, self._device_id, value
            )
            
            if success:
                _LOGGER.info(
                    "Successfully set temperature offset to %s for device %s in home %s",
                    value, self._device_id, self._home_id
                )
                # Refresh data after successful update
                await self.coordinator.async_request_refresh()
            else:
                _LOGGER.error(
                    "Failed to set temperature offset for device %s in home %s",
                    self._device_id, self._home_id
                )
                
        except Exception as e:
            _LOGGER.error(
                "Error setting temperature offset for device %s in home %s: %s",
                self._device_id, self._home_id, e
            )
            raise
