"""Tado X Cloud Integration for Home Assistant."""
import logging
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.const import Platform

from .const import DOMAIN
from .coordinator import TadoDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

from typing import List
PLATFORMS: List[Platform] = [Platform.SENSOR, Platform.NUMBER]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Tado X from a config entry."""
    try:
        coordinator = TadoDataUpdateCoordinator(hass, entry)
        
        hass.data.setdefault(DOMAIN, {})
        hass.data[DOMAIN][entry.entry_id] = coordinator
        
        # Verify tokens are loaded from config entry (persisted across restarts)
        access_token = entry.data.get("access_token")
        refresh_token = entry.data.get("refresh_token")
        if access_token and refresh_token:
            _LOGGER.info("Tokens loaded from config entry - will persist across HA restarts")
        elif access_token:
            _LOGGER.warning("Access token loaded but refresh token missing - automatic refresh may not work")
        else:
            _LOGGER.error("No tokens found in config entry - integration needs reconfiguration")
        
        # Schedule initial token refresh if needed
        await coordinator._schedule_initial_token_refresh()
        
        # Force the coordinator to start fetching data immediately BEFORE platforms setup
        # This will automatically refresh tokens if they are expired
        _LOGGER.info("Starting coordinator data fetch (will auto-refresh expired tokens if needed)")
        try:
            await coordinator.async_config_entry_first_refresh()
            _LOGGER.info("Coordinator first refresh completed")
        except Exception as e:
            _LOGGER.error("Coordinator first refresh failed: %s", e)
            # Continue anyway - the coordinator will retry later
        
        # Set up all platforms for this config entry (sensors/numbers created with fresh data)
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        _LOGGER.info("Platforms setup completed")
        
        # Register services
        await async_register_services(hass, coordinator)
        _LOGGER.info("Services registered")
        
        _LOGGER.info("Tado X integration setup completed successfully")
        return True
    except Exception as e:
        _LOGGER.error("Failed to setup Tado X integration: %s", e)
        return False


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    
    if unload_ok:
        coordinator = hass.data[DOMAIN].pop(entry.entry_id)
        await coordinator.async_close()
    
    return unload_ok


async def async_register_services(hass: HomeAssistant, coordinator) -> None:
    """Register services for Tado X."""
    from .services import async_setup_entry as setup_services
    await setup_services(hass, coordinator.entry, None)
