"""Sensor platform for Tado X integration."""
import logging
from typing import Any, Dict, Optional
import voluptuous as vol

from homeassistant.components.sensor import SensorEntity, SensorDeviceClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers import entity_platform
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.helpers.device_registry import DeviceInfo

from .const import DOMAIN, MIN_TEMPERATURE_OFFSET, MAX_TEMPERATURE_OFFSET

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Tado X sensor entities."""
    coordinator = hass.data[DOMAIN][config_entry.entry_id]
    
    _LOGGER.info("Setting up Tado X sensor entities")
    _LOGGER.info("Coordinator data: %s", coordinator.data)
    
    entities = []
    
    # Create temperature sensors for each room (Tado X)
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
            
            # Temperature sensor
            entities.append(
                TadoTemperatureSensor(
                    coordinator=coordinator,
                    home_id=home_id,
                    room_id=room_id,
                    room_name=room_name,
                )
            )
            
            # Humidity sensor (if available)
            entities.append(
                TadoHumiditySensor(
                    coordinator=coordinator,
                    home_id=home_id,
                    room_id=room_id,
                    room_name=room_name,
                )
            )
    
    _LOGGER.info("Created %d sensor entities", len(entities))
    async_add_entities(entities)

    # Note: entity service registration moved to services.yaml/service handler to avoid deprecation warning


class TadoTemperatureSensor(CoordinatorEntity, SensorEntity):
    """Representation of a Tado temperature sensor."""

    def __init__(
        self,
        coordinator,
        home_id: int,
        room_id: Optional[int] = None,
        room_name: Optional[str] = None,
        zone_id: Optional[int] = None,
        zone_name: Optional[str] = None,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._home_id = home_id
        self._room_id = room_id
        self._room_name = room_name
        self._zone_id = zone_id
        self._zone_name = zone_name
        
        # Use room or zone data
        if room_name:
            self._attr_name = f"Tado {room_name} Temperature"
            self._attr_unique_id = f"tado_x_{home_id}_room_{room_id}_temperature"
        else:
            self._attr_name = f"Tado {zone_name} Temperature"
            self._attr_unique_id = f"tado_x_{home_id}_zone_{zone_id}_temperature"
            
        self._attr_device_class = SensorDeviceClass.TEMPERATURE
        self._attr_native_unit_of_measurement = "°C"

    @property
    def device_info(self) -> DeviceInfo:
        # Represent a room as a device for grouping sensors
        if self._room_id:
            return DeviceInfo(
                identifiers={(DOMAIN, f"room_{self._home_id}_{self._room_id}")},
                manufacturer="tado°",
                name=f"Tado {self._room_name}",
                model="Tado X Room",
            )
        # Zone fallback
        return DeviceInfo(
            identifiers={(DOMAIN, f"zone_{self._home_id}_{self._zone_id}")},
            manufacturer="tado°",
            name=f"Tado {self._zone_name}",
            model="Tado Zone",
        )

    @property
    def native_value(self) -> Optional[float]:
        """Return the temperature value."""
        # Try to get temperature from room data first (Tado X)
        if self._room_id:
            rooms = self.coordinator.data.get("rooms", {}).get(self._home_id, [])
            for room in rooms:
                if room["id"] == self._room_id:
                    # Tado X rooms API returns temperature in sensorDataPoints.insideTemperature.value
                    sensor_points = room.get("sensorDataPoints", {})
                    inside_temp = sensor_points.get("insideTemperature")
                    if isinstance(inside_temp, dict):
                        # two possible shapes observed: {value: 20.5} or {celsius: 20.5}
                        value = inside_temp.get("value")
                        if value is None:
                            value = inside_temp.get("celsius")
                        return value
                    break
        
        # Fallback to zone data (traditional Tado)
        if self._zone_id:
            zone_states = self.coordinator.data.get("zone_states", {}).get(self._home_id, {})
            zone_state = zone_states.get(self._zone_id, {})
            
            sensor_data_points = zone_state.get("sensorDataPoints", {})
            inside_temperature = sensor_data_points.get("insideTemperature")
            
            if inside_temperature:
                return inside_temperature.get("celsius")
        
        return None

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        """Return additional state attributes."""
        attributes = {
            "home_id": self._home_id,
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
        
        # Try to get additional data from room (Tado X)
        if self._room_id:
            rooms = self.coordinator.data.get("rooms", {}).get(self._home_id, [])
            for room in rooms:
                if room["id"] == self._room_id:
                    sensor_points = room.get("sensorDataPoints", {})
                    inside_temp = sensor_points.get("insideTemperature", {})
                    if isinstance(inside_temp, dict):
                        ts = inside_temp.get("timestamp") or inside_temp.get("time")
                        attributes.update({
                            "timestamp": ts,
                        })
                    
                    # Add temperature offset from room devices
                    devices = room.get("devices", []) or []
                    _LOGGER.debug("Temperature sensor room %s devices: %s", self._room_id, devices)
                    for device in devices:
                        temp_offset = device.get("temperatureOffset")
                        if temp_offset is not None:
                            attributes["temperature_offset"] = temp_offset
                            attributes["device_serial"] = device.get("serialNumber")
                            attributes["device_type"] = device.get("type")
                            attributes["firmware_version"] = device.get("firmwareVersion")
                            attributes["battery_state"] = device.get("batteryState")
                            attributes["connection_state"] = device.get("connection", {}).get("state")
                            attributes["temperature_as_measured"] = device.get("temperatureAsMeasured")
                            _LOGGER.debug("Found temperature offset %s for device %s", temp_offset, device.get("serialNumber"))
                            break
                    
                    if not devices:
                        _LOGGER.debug("No devices found in temperature sensor room %s data", self._room_id)
                    break
        
        # Fallback to zone data (traditional Tado)
        elif self._zone_id:
            zone_states = self.coordinator.data.get("zone_states", {}).get(self._home_id, {})
            zone_state = zone_states.get(self._zone_id, {})
            
            sensor_data_points = zone_state.get("sensorDataPoints", {})
            inside_temperature = sensor_data_points.get("insideTemperature", {})
            
            if inside_temperature:
                attributes.update({
                    "fahrenheit": inside_temperature.get("fahrenheit"),
                    "timestamp": inside_temperature.get("timestamp"),
                })
        
        return attributes

    async def async_set_temperature_offset(self, offset: float) -> None:
        """Entity service: set temperature offset for the valve in this room."""
        device_serial = self._resolve_device_serial()
        if not device_serial:
            _LOGGER.warning(
                "No device with temperature offset found for room %s (home %s)",
                self._room_id,
                self._home_id,
            )
            return
        await self.coordinator.async_set_temperature_offset(self._home_id, device_serial, offset)

    def _resolve_device_serial(self) -> Optional[str]:
        """Find the most suitable device serial in this room for offset updates."""
        if not self._room_id:
            return None
        rooms = self.coordinator.data.get("rooms", {}).get(self._home_id, [])
        for room in rooms:
            if room.get("id") != self._room_id:
                continue
            devices = room.get("devices", []) or []
            # Prefer devices that expose temperatureOffset
            for device in devices:
                if device.get("temperatureOffset") is not None and device.get("serialNumber"):
                    return device.get("serialNumber")
            # Then prefer valves (type starts with VA)
            for device in devices:
                dev_type = str(device.get("type", ""))
                if dev_type.startswith("VA") and device.get("serialNumber"):
                    return device.get("serialNumber")
            # Fallback: first device with serial
            for device in devices:
                if device.get("serialNumber"):
                    return device.get("serialNumber")
        return None


class TadoHumiditySensor(CoordinatorEntity, SensorEntity):
    """Representation of a Tado humidity sensor."""

    def __init__(
        self,
        coordinator,
        home_id: int,
        room_id: Optional[int] = None,
        room_name: Optional[str] = None,
        zone_id: Optional[int] = None,
        zone_name: Optional[str] = None,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._home_id = home_id
        self._room_id = room_id
        self._room_name = room_name
        self._zone_id = zone_id
        self._zone_name = zone_name
        
        # Use room or zone data
        if room_name:
            self._attr_name = f"Tado {room_name} Humidity"
            self._attr_unique_id = f"tado_x_{home_id}_room_{room_id}_humidity"
        else:
            self._attr_name = f"Tado {zone_name} Humidity"
            self._attr_unique_id = f"tado_x_{home_id}_zone_{zone_id}_humidity"
            
        self._attr_device_class = SensorDeviceClass.HUMIDITY
        self._attr_native_unit_of_measurement = "%"

    @property
    def device_info(self) -> DeviceInfo:
        if self._room_id:
            return DeviceInfo(
                identifiers={(DOMAIN, f"room_{self._home_id}_{self._room_id}")},
                manufacturer="tado°",
                name=f"Tado {self._room_name}",
                model="Tado X Room",
            )
        return DeviceInfo(
            identifiers={(DOMAIN, f"zone_{self._home_id}_{self._zone_id}")},
            manufacturer="tado°",
            name=f"Tado {self._zone_name}",
            model="Tado Zone",
        )

    @property
    def native_value(self) -> Optional[float]:
        """Return the humidity value."""
        # Try to get humidity from room data first (Tado X)
        if self._room_id:
            rooms = self.coordinator.data.get("rooms", {}).get(self._home_id, [])
            for room in rooms:
                if room["id"] == self._room_id:
                    # Tado X rooms API: sensorDataPoints.humidity.percentage
                    sensor_points = room.get("sensorDataPoints", {})
                    humidity = sensor_points.get("humidity")
                    if isinstance(humidity, dict):
                        value = humidity.get("percentage") or humidity.get("value")
                        return value
                    break
        
        # Fallback to zone data (traditional Tado)
        if self._zone_id:
            zone_states = self.coordinator.data.get("zone_states", {}).get(self._home_id, {})
            zone_state = zone_states.get(self._zone_id, {})
            
            sensor_data_points = zone_state.get("sensorDataPoints", {})
            humidity = sensor_data_points.get("humidity")
            
            if humidity:
                return humidity.get("percentage")
        
        return None

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        """Return additional state attributes."""
        attributes = {
            "home_id": self._home_id,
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
        
        # Try to get additional data from room (Tado X)
        if self._room_id:
            rooms = self.coordinator.data.get("rooms", {}).get(self._home_id, [])
            for room in rooms:
                if room["id"] == self._room_id:
                    sensor_points = room.get("sensorDataPoints", {})
                    humidity = sensor_points.get("humidity", {})
                    if humidity:
                        ts = humidity.get("timestamp") or humidity.get("time")
                        attributes.update({
                            "timestamp": ts,
                        })
                    
                    # Add temperature offset from room devices
                    devices = room.get("devices", []) or []
                    for device in devices:
                        temp_offset = device.get("temperatureOffset")
                        if temp_offset is not None:
                            attributes["temperature_offset"] = temp_offset
                            attributes["device_serial"] = device.get("serialNumber")
                            attributes["device_type"] = device.get("type")
                            attributes["firmware_version"] = device.get("firmwareVersion")
                            attributes["battery_state"] = device.get("batteryState")
                            attributes["connection_state"] = device.get("connection", {}).get("state")
                            attributes["temperature_as_measured"] = device.get("temperatureAsMeasured")
                            break
                    break
        
        # Fallback to zone data (traditional Tado)
        elif self._zone_id:
            zone_states = self.coordinator.data.get("zone_states", {}).get(self._home_id, {})
            zone_state = zone_states.get(self._zone_id, {})
            
            sensor_data_points = zone_state.get("sensorDataPoints", {})
            humidity = sensor_data_points.get("humidity", {})
            
            if humidity:
                attributes.update({
                    "timestamp": humidity.get("timestamp"),
                })
        
        return attributes
