"""Data update coordinator for Tado X integration."""
import asyncio
import json
import logging
import os
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.helpers.event import async_track_point_in_time

from .api import TadoApiClient
from .auth import auto_authenticate
from .const import (
    WEB_APP_CLIENT_ID,
    UPDATE_INTERVAL,
    DOMAIN,
)

# Backup file path for token recovery
TOKEN_BACKUP_FILENAME = "tado_x_tokens_backup.json"

_LOGGER = logging.getLogger(__name__)


class TadoDataUpdateCoordinator(DataUpdateCoordinator):
    """Class to manage fetching data from the Tado API."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the coordinator."""
        self.entry = entry
        
        # Get tokens from config entry - these should persist across HA restarts
        access_token = entry.data.get("access_token")
        refresh_token = entry.data.get("refresh_token")
        token_expires_in = entry.data.get("token_expires_in")
        token_expires_at_str = entry.data.get("token_expires_at")
        # Get client_id from config entry, fallback to WEB_APP_CLIENT_ID
        client_id = entry.data.get("client_id", WEB_APP_CLIENT_ID)
        
        # Log token status for debugging
        _LOGGER.info("=== Loading tokens from config entry on HA restart ===")
        _LOGGER.info("Access token present: %s", "Yes" if access_token else "No")
        _LOGGER.info("Refresh token present: %s", "Yes" if refresh_token else "No")
        _LOGGER.info("Token expires_in: %s", token_expires_in if token_expires_in else "Unknown")
        _LOGGER.info("Token expires_at: %s", token_expires_at_str if token_expires_at_str else "Unknown")
        _LOGGER.info("Client ID: %s", client_id)
        
        # Validate that tokens are properly stored
        if not access_token:
            _LOGGER.warning("No access token found in config entry! Integration may need reconfiguration.")
        if not refresh_token:
            _LOGGER.warning("No refresh token found in config entry! Automatic token refresh may not work.")
        
        self.api = TadoApiClient(
            client_id=client_id,
            access_token=access_token,
            refresh_token=refresh_token,
        )
        
        # Set up token refresh callbacks
        self.api._on_token_refreshed = self._on_token_refreshed
        self.api._on_token_refresh_failed = self._on_token_refresh_failed
        # Give API client reference to coordinator for reauth check
        self.api._coordinator = self
        _LOGGER.info("=== CALLBACK SETUP ===")
        _LOGGER.info("_on_token_refreshed callback set: %s", hasattr(self.api, '_on_token_refreshed'))
        _LOGGER.info("_on_token_refresh_failed callback set: %s", hasattr(self.api, '_on_token_refresh_failed'))
        _LOGGER.info("Callback function: %s", self._on_token_refresh_failed.__name__ if hasattr(self, '_on_token_refresh_failed') else "None")
        
        # Set expiration time if available - prefer saved timestamp over calculated
        if token_expires_at_str and access_token:
            try:
                # Parse saved ISO timestamp
                self.api._token_expires_at = datetime.fromisoformat(token_expires_at_str)
                _LOGGER.info("Token expiration restored from saved timestamp: %s", self.api._token_expires_at)
                
                # Check if token is already expired or expires very soon
                time_until_expiry = (self.api._token_expires_at - datetime.now()).total_seconds()
                if time_until_expiry <= 0:
                    _LOGGER.warning("Token is EXPIRED (expired %.0f seconds ago).", -time_until_expiry)
                    # If token is expired and no refresh token, trigger reauth immediately
                    if not refresh_token:
                        _LOGGER.error("Token expired and no refresh token available - triggering reauthentication")
                        self.hass.async_create_task(self._on_token_refresh_failed())
                    else:
                        _LOGGER.info("Will attempt refresh on first API call")
                elif time_until_expiry < 60:
                    _LOGGER.warning("Token expires VERY SOON (in %.0f seconds). Will refresh immediately on first API call.", time_until_expiry)
                else:
                    _LOGGER.info("Token is valid for %.0f more seconds", time_until_expiry)
            except (ValueError, TypeError) as e:
                _LOGGER.warning("Failed to parse token expiration timestamp: %s, will calculate from expires_in", e)
                # Fallback to calculating from expires_in
                if token_expires_in:
                    self.api._token_expires_at = datetime.now() + timedelta(seconds=token_expires_in - 60)
                    _LOGGER.info("Token expiration calculated from expires_in: %s", self.api._token_expires_at)
        elif token_expires_in and access_token:
            # Fallback: calculate from expires_in (legacy support)
            self.api._token_expires_at = datetime.now() + timedelta(seconds=token_expires_in - 60)
            _LOGGER.info("Token expiration calculated from expires_in: %s", self.api._token_expires_at)
        
        # Schedule initial token refresh if needed (will be scheduled after coordinator is ready)
        self._needs_initial_schedule = (self.api._token_expires_at is not None and access_token is not None)
        
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=UPDATE_INTERVAL),
        )
        
        # Store reference for token refresh scheduling
        self._token_refresh_unsub = None
        
        # Initialize with empty data structure
        self.data = {
            "homes": [],
            "rooms": {},
            "zones": {},
            "devices": {},
            "zone_states": {},
        }
        self._reauth_in_progress = False
        self._reauth_flow_started = False  # Track if reauth flow has been started

    async def _async_update_data(self) -> Dict[str, Any]:
        """Update data via library."""
        _LOGGER.info("Starting data update")
        
        # Don't proactively refresh here - let _ensure_authenticated handle it
        # This prevents race conditions with scheduled refreshes
        # The scheduled refresh will handle token renewal, and _ensure_authenticated
        # will refresh only if the token is actually expired
        
        # Initialize with empty data structure
        data = {
            "homes": [],
            "rooms": {},
            "zones": {},
            "devices": {},
            "zone_states": {},
        }
        
        try:
            # Get homes (via /me)
            homes = await self.api.async_get_homes()
            if not homes:
                _LOGGER.warning("No homes found")
                return data
            
            data["homes"] = homes
            
            # Get data for each home
            for home in homes:
                home_id = home["id"]
                _LOGGER.info("Getting data for home %s", home_id)
                
                try:
                    # Get rooms for Tado X devices (this is the main endpoint)
                    rooms = await self.api.async_get_rooms(home_id)
                    data["rooms"][home_id] = rooms
                    _LOGGER.info("Found %d rooms for home %s", len(rooms), home_id)
                    
                    # Try to get roomsAndDevices data to enrich room information with devices
                    try:
                        rooms_and_devices = await self.api.async_get_rooms_and_devices(home_id)
                        if rooms_and_devices:
                            _LOGGER.info("RoomsAndDevices data structure: %s", list(rooms_and_devices.keys()) if isinstance(rooms_and_devices, dict) else type(rooms_and_devices))
                            _LOGGER.debug("Full roomsAndDevices data: %s", rooms_and_devices)
                            
                            # Merge device information into rooms
                            rooms_with_devices = []
                            for room in rooms:
                                room_id = room.get("id")
                                room_with_devices = room.copy()
                                
                                # Look for devices for this room in roomsAndDevices
                                room_devices = []
                                
                                if "rooms" in rooms_and_devices and isinstance(rooms_and_devices["rooms"], list):
                                    for rad_room in rooms_and_devices["rooms"]:
                                        # roomsAndDevices uses roomId, not id
                                        if rad_room.get("roomId") == room_id:
                                            room_devices.extend(rad_room.get("devices", []))
                                            _LOGGER.info("Found %d devices for room %s via roomsAndDevices", len(rad_room.get("devices", [])), room_id)
                                            break
                                
                                # Add devices to room data
                                if room_devices:
                                    room_with_devices["devices"] = room_devices
                                    _LOGGER.info("Added %d devices to room %s", len(room_devices), room_id)
                                else:
                                    _LOGGER.debug("No devices found for room %s in roomsAndDevices", room_id)
                                
                                rooms_with_devices.append(room_with_devices)
                            
                            # Update rooms data with device information
                            data["rooms"][home_id] = rooms_with_devices
                            
                    except Exception as e:
                        _LOGGER.debug("Could not get roomsAndDevices data for home %s: %s", home_id, e)
                    
                    # For Tado X, we don't need zones and devices endpoints
                    # They return 404 because Tado X uses a different API structure
                    data["zones"][home_id] = []
                    data["devices"][home_id] = []
                    data["zone_states"][home_id] = {}
                    
                except Exception as e:
                    _LOGGER.warning("Failed to get data for home %s: %s", home_id, e)
                    # Continue with other homes
            
            _LOGGER.info("Data update completed successfully")
            _LOGGER.info("Homes: %s", len(data["homes"]))
            _LOGGER.info("Rooms: %s", data["rooms"])
            _LOGGER.info("Zones: %s", data["zones"])
            _LOGGER.info("Devices: %s", data["devices"])
            
            return data
            
        except Exception as error:
            _LOGGER.error("Error communicating with Tado API: %s", error)
            
            # Check if this is an authentication error
            if "Authentication failed" in str(error) or "token expired" in str(error).lower():
                _LOGGER.warning("Authentication error detected, clearing invalid tokens")
                # Clear invalid tokens from config entry
                try:
                    new_data = self.entry.data.copy()
                    new_data.pop("refresh_token", None)
                    new_data.pop("token_expires_in", None)
                    self.hass.config_entries.async_update_entry(self.entry, data=new_data)
                except Exception as e:
                    _LOGGER.error("Failed to clear invalid tokens: %s", e)
            
            # Don't raise UpdateFailed during initial setup, just return empty data
            # This allows the integration to be set up even if API calls fail
            return data

    async def async_set_temperature_offset(
        self, home_id: int, device_id: str, offset: float
    ) -> bool:
        """Set temperature offset for a device."""
        try:
            success = await self.api.async_set_temperature_offset(home_id, device_id, offset)
            if success:
                # Refresh data after successful update
                await self.async_request_refresh()
            return success
        except Exception as error:
            _LOGGER.error("Failed to set temperature offset: %s", error)
            return False

    async def _schedule_initial_token_refresh(self) -> None:
        """Schedule initial token refresh after coordinator is ready."""
        # Try to restore tokens from backup if they're missing
        if not self.api._access_token or not self.api._refresh_token:
            _LOGGER.warning("Tokens missing from config entry, attempting to restore from backup...")
            backup_data = await self._restore_tokens_from_backup()
            if backup_data:
                # Restore tokens to API client
                self.api._access_token = backup_data.get("access_token")
                self.api._refresh_token = backup_data.get("refresh_token")
                expires_at_str = backup_data.get("token_expires_at")
                if expires_at_str:
                    try:
                        self.api._token_expires_at = datetime.fromisoformat(expires_at_str)
                    except ValueError:
                        pass
                
                # Also update config entry to persist the restored tokens
                if self.api._access_token and self.api._refresh_token:
                    new_data = self.entry.data.copy()
                    new_data["access_token"] = self.api._access_token
                    new_data["refresh_token"] = self.api._refresh_token
                    new_data["token_expires_in"] = backup_data.get("token_expires_in", 599)
                    new_data["token_expires_at"] = expires_at_str
                    self.hass.config_entries.async_update_entry(self.entry, data=new_data)
                    _LOGGER.info("✅ Tokens restored from backup and saved to config entry!")
                    self._needs_initial_schedule = True
        
        if not self._needs_initial_schedule:
            return
        
        if not self.api._token_expires_at:
            return
        
        time_until_expiry = (self.api._token_expires_at - datetime.now()).total_seconds()
        
        # Use 10 minutes or 20% of lifetime, whichever is smaller (more conservative)
        if time_until_expiry > 0:
            refresh_buffer = min(600, max(120, int(time_until_expiry * 0.2)))  # 10 min max, 2 min min, or 20% of lifetime
        else:
            refresh_buffer = 600  # Default to 10 minutes if already expired
        
        if time_until_expiry > refresh_buffer:
            # Schedule refresh well before expiry
            refresh_time = self.api._token_expires_at - timedelta(seconds=refresh_buffer)
            _LOGGER.info("Scheduling initial token refresh at: %s (%d seconds before expiry)", 
                       refresh_time, refresh_buffer)
            self._schedule_token_refresh_at(refresh_time)
        elif time_until_expiry > 0:
            # Less than buffer remaining, refresh in 30 seconds
            refresh_time = datetime.now() + timedelta(seconds=30)
            _LOGGER.info("Token expires soon (%.0f seconds), scheduling refresh at: %s", 
                       time_until_expiry, refresh_time)
            self._schedule_token_refresh_at(refresh_time)
        else:
            # Already expired, try refresh immediately
            _LOGGER.warning("Token already expired, will attempt refresh immediately")
            self.hass.async_create_task(self._async_token_refresh())
    
    async def async_close(self) -> None:
        """Close the API client."""
        # Cancel any scheduled token refresh
        if self._token_refresh_unsub:
            self._token_refresh_unsub()
            self._token_refresh_unsub = None
        await self.api.async_close()

    def _get_backup_file_path(self) -> str:
        """Get the path to the token backup file."""
        return os.path.join(self.hass.config.config_dir, TOKEN_BACKUP_FILENAME)
    
    async def _backup_tokens_to_file(self, access_token: str, refresh_token: str, expires_in: int, expires_at: datetime) -> None:
        """Backup tokens to a file for recovery purposes."""
        try:
            backup_data = {
                "access_token": access_token,
                "refresh_token": refresh_token,
                "token_expires_in": expires_in,
                "token_expires_at": expires_at.isoformat(),
                "saved_at": datetime.now().isoformat(),
                "entry_id": self.entry.entry_id,
            }
            backup_path = self._get_backup_file_path()
            
            # Write to file asynchronously
            def _write_backup():
                with open(backup_path, 'w') as f:
                    json.dump(backup_data, f, indent=2)
            
            await self.hass.async_add_executor_job(_write_backup)
            _LOGGER.debug("Token backup saved to %s", backup_path)
        except Exception as e:
            _LOGGER.warning("Failed to backup tokens to file: %s", e)
    
    async def _restore_tokens_from_backup(self) -> Optional[Dict[str, Any]]:
        """Try to restore tokens from backup file if config entry has no tokens."""
        try:
            backup_path = self._get_backup_file_path()
            
            def _read_backup():
                if os.path.exists(backup_path):
                    with open(backup_path, 'r') as f:
                        return json.load(f)
                return None
            
            backup_data = await self.hass.async_add_executor_job(_read_backup)
            
            if backup_data and backup_data.get("entry_id") == self.entry.entry_id:
                # Check if backup is recent (less than 24 hours old)
                saved_at_str = backup_data.get("saved_at")
                if saved_at_str:
                    saved_at = datetime.fromisoformat(saved_at_str)
                    age_hours = (datetime.now() - saved_at).total_seconds() / 3600
                    if age_hours < 24:
                        _LOGGER.info("Found valid token backup (%.1f hours old), restoring...", age_hours)
                        return backup_data
                    else:
                        _LOGGER.warning("Token backup is too old (%.1f hours), not restoring", age_hours)
            return None
        except Exception as e:
            _LOGGER.warning("Failed to restore tokens from backup: %s", e)
            return None

    async def _on_token_refreshed(self, access_token: str, refresh_token: str, expires_in: int) -> None:
        """Handle token refresh by updating the config entry - tokens are persisted across HA restarts."""
        try:
            # Calculate new expiration timestamp
            new_expires_at = datetime.now() + timedelta(seconds=expires_in)
            
            # Update the API client's tokens immediately to keep them in sync
            self.api._access_token = access_token
            
            # CRITICAL: Always preserve the refresh token - even if Tado didn't send a new one
            # If refresh_token is None or empty, keep the existing one from the API client
            if refresh_token:
                self.api._refresh_token = refresh_token
                _LOGGER.info("Refresh token updated in API client (length: %d)", len(refresh_token))
            elif self.api._refresh_token:
                # Tado didn't send a new refresh token, but we have an existing one - keep it!
                refresh_token = self.api._refresh_token
                _LOGGER.info("No new refresh token from Tado - preserving existing refresh token (length: %d)", 
                           len(refresh_token))
            else:
                _LOGGER.error("⚠️ WARNING: No refresh token available! Automatic token refresh will not work!")
            
            self.api._token_expires_at = new_expires_at
            
            # Update the config entry with new tokens - this persists them to disk
            # CRITICAL: Always save the refresh token (even if unchanged) to ensure persistence
            new_data = self.entry.data.copy()
            new_data["access_token"] = access_token
            if refresh_token:
                new_data["refresh_token"] = refresh_token
                _LOGGER.info("Refresh token saved to config entry (length: %d)", len(refresh_token))
            else:
                _LOGGER.error("⚠️ WARNING: No refresh token to save to config entry! This will break automatic token refresh!")
            new_data["token_expires_in"] = expires_in
            new_data["token_expires_at"] = new_expires_at.isoformat()
            
            # Update the config entry - this saves to HA's storage
            self.hass.config_entries.async_update_entry(self.entry, data=new_data)
            
            # BACKUP: Also save tokens to a file for recovery in case config entry is corrupted
            await self._backup_tokens_to_file(access_token, refresh_token, expires_in, new_expires_at)
            _LOGGER.info("=== Token refresh successful - saved to config entry ===")
            _LOGGER.info("New access token saved: %s", "***" if access_token else "None")
            _LOGGER.info("New refresh token saved: %s", "***" if refresh_token else "None")
            _LOGGER.info("Token expires at: %s", new_expires_at)
            _LOGGER.info("Tokens will persist across HA restarts")
            
            # Clear any outstanding authentication notifications
            self.hass.async_create_task(
                self.hass.services.async_call(
                    "persistent_notification",
                    "dismiss",
                    {"notification_id": "tado_x_auth_issue"},
                )
            )

            if self._reauth_in_progress:
                _LOGGER.info("Reauthentication completed successfully")
                self._reauth_in_progress = False
                self._reauth_flow_started = False  # Reset flag when reauth completes successfully

            # Schedule next refresh - use 10 minutes or 20% of lifetime, whichever is smaller (more conservative)
            # This keeps tokens fresh and prevents expiration issues without being too aggressive
            refresh_buffer = min(600, max(120, int(expires_in * 0.2)))  # 10 min max, 2 min min, or 20% of lifetime
            time_until_refresh = expires_in - refresh_buffer
            if time_until_refresh > 0:
                refresh_time = datetime.now() + timedelta(seconds=time_until_refresh)
                _LOGGER.info("Scheduling next token refresh at: %s (%d seconds before expiry)", 
                           refresh_time, refresh_buffer)
                self._schedule_token_refresh_at(refresh_time)
            else:
                # Token expires very soon, schedule immediate refresh
                _LOGGER.warning("Token expires very soon (%.0f seconds), scheduling immediate refresh", expires_in)
                self.hass.async_create_task(self._async_token_refresh())
            
        except Exception as e:
            _LOGGER.error("Failed to update config entry with refreshed tokens: %s", e)
            _LOGGER.error("WARNING: Tokens may not persist across HA restarts!")
    
    async def _on_token_refresh_failed(self) -> None:
        """Handle token refresh failure by clearing invalid refresh token.
        
        This is only called when the refresh token is definitively invalid (e.g., invalid_grant error).
        Temporary errors should not trigger this callback.
        """
        # Prevent multiple simultaneous calls
        if self._reauth_in_progress or self._reauth_flow_started:
            _LOGGER.debug("Reauthentication already in progress or flow already started, skipping callback (in_progress=%s, flow_started=%s)", 
                         self._reauth_in_progress, self._reauth_flow_started)
            return
        
        _LOGGER.error("=== TOKEN REFRESH FAILED CALLBACK TRIGGERED ===")
        _LOGGER.error("This means the refresh token is permanently invalid and reauthentication is required")
        
        # FIRST: Try auto-authentication if credentials are stored
        username = self.entry.data.get("username")
        password = self.entry.data.get("password")
        
        if username and password:
            _LOGGER.info("=== ATTEMPTING AUTO-AUTHENTICATION ===")
            _LOGGER.info("Credentials found in config, trying automatic re-login...")
            try:
                tokens = await auto_authenticate(username, password)
                if tokens and tokens.get("access_token") and tokens.get("refresh_token"):
                    _LOGGER.info("✅ Auto-authentication successful!")
                    
                    # Update API client
                    self.api._access_token = tokens["access_token"]
                    self.api._refresh_token = tokens["refresh_token"]
                    expires_in = tokens.get("expires_in", 599)
                    self.api._token_expires_at = datetime.now() + timedelta(seconds=expires_in)
                    
                    # Save to config entry
                    await self._on_token_refreshed(
                        tokens["access_token"],
                        tokens["refresh_token"],
                        expires_in
                    )
                    
                    _LOGGER.info("Auto-authentication complete - tokens saved!")
                    return
                else:
                    _LOGGER.warning("Auto-authentication returned incomplete tokens")
            except Exception as e:
                _LOGGER.error("Auto-authentication failed: %s", e)
        else:
            _LOGGER.info("No credentials stored - cannot auto-authenticate")
        
        # SECOND: Try to restore from backup before giving up
        _LOGGER.warning("Attempting to restore tokens from backup as last resort...")
        backup_data = await self._restore_tokens_from_backup()
        if backup_data and backup_data.get("refresh_token"):
            backup_refresh = backup_data.get("refresh_token")
            # Only use backup if it's a DIFFERENT refresh token (might still be valid)
            if backup_refresh and backup_refresh != self.api._refresh_token:
                _LOGGER.info("Found different refresh token in backup, will try using it")
                self.api._access_token = backup_data.get("access_token")
                self.api._refresh_token = backup_refresh
                expires_at_str = backup_data.get("token_expires_at")
                if expires_at_str:
                    try:
                        self.api._token_expires_at = datetime.fromisoformat(expires_at_str)
                    except ValueError:
                        pass
                # Don't proceed with reauth - let the next API call try the restored tokens
                _LOGGER.info("Restored tokens from backup - will retry with these tokens")
                return
            else:
                _LOGGER.warning("Backup has same refresh token, cannot recover")
        
        try:
            # Mark reauth as in progress IMMEDIATELY to prevent multiple calls
            self._reauth_in_progress = True
            
            # Clear tokens from API client
            self.api._access_token = None
            self.api._refresh_token = None
            self.api._token_expires_at = None
            _LOGGER.info("Cleared invalid tokens from API client")
            
            # Update the config entry to remove the invalid refresh token
            new_data = self.entry.data.copy()
            new_data.pop("refresh_token", None)  # Remove invalid refresh token
            new_data.pop("token_expires_in", None)  # Remove expiration info
            new_data.pop("token_expires_at", None)  # Remove expiration timestamp
            
            # Update the config entry
            self.hass.config_entries.async_update_entry(self.entry, data=new_data)
            _LOGGER.warning("Config entry updated - invalid refresh token removed")
            
            # Always try to start reauth (already checked _reauth_in_progress above)
            _LOGGER.error("=== STARTING REAUTHENTICATION FLOW ===")
            try:
                self._reauth_flow_started = True  # Mark that we've started the flow
                _LOGGER.warning("Starting Home Assistant reauthentication flow for Tado X")
                
                # Create persistent notification FIRST (most visible)
                try:
                    await self.hass.services.async_call(
                        "persistent_notification",
                        "create",
                        {
                            "title": "🔴 URGENTE: Tado X - Riautenticazione Necessaria",
                            "message": (
                                "**L'autenticazione con Tado X è scaduta e deve essere rinnovata.**\n\n"
                                "**Istruzioni:**\n"
                                "1. Vai in **Impostazioni** → **Dispositivi e servizi**\n"
                                "2. Clicca su **Tado X Cloud Integration**\n"
                                "3. Clicca sui **3 puntini** → **Riautentica**\n"
                                "4. Segui la procedura guidata (1-2 minuti)\n\n"
                                "**✅ I tuoi dispositivi e configurazioni saranno mantenuti**\n\n"
                                "Se non vedi l'opzione 'Riautentica', usa il servizio **tado_x.trigger_reauth**"
                            ),
                            "notification_id": "tado_x_auth_issue"
                        }
                    )
                    _LOGGER.info("Persistent notification created successfully")
                except Exception as notif_error:
                    _LOGGER.error("Failed to create persistent notification: %s", notif_error)
                
                # Use a small delay to ensure Home Assistant is fully ready
                async def _start_reauth_flow():
                    try:
                        await asyncio.sleep(3)  # Longer delay to ensure HA is fully ready
                        _LOGGER.info("=== STARTING REAUTH FLOW (after delay) ===")
                        
                        # Initiate reauth flow
                        _LOGGER.info("Attempting to start reauth flow using async_init...")
                        result = await self.hass.config_entries.flow.async_init(
                            DOMAIN,
                            context={
                                "source": "reauth",
                                "entry_id": self.entry.entry_id,
                            },
                            data=self.entry.data,
                        )
                        _LOGGER.info("✅ Reauth flow initiated successfully with result: %s", result)
                        _LOGGER.info("Check Settings > Devices & Services > Tado X for reauthentication option")
                        _LOGGER.info("User should see a form with user code to authorize")
                    except Exception as flow_error:
                        _LOGGER.error("❌ Failed to start reauth flow: %s", flow_error)
                        _LOGGER.error("Error type: %s, Error details: %s", type(flow_error).__name__, str(flow_error))
                        import traceback
                        _LOGGER.error("Traceback: %s", traceback.format_exc())
                        _LOGGER.error("⚠️ Automatic reauthentication failed. Please use service tado_x.trigger_reauth manually")
                        # Reset flags so user can try again
                        self._reauth_in_progress = False
                        self._reauth_flow_started = False
                
                self.hass.async_create_task(_start_reauth_flow())
                _LOGGER.info("Reauthentication task created - will execute in 3 seconds")
            except Exception as reauth_error:
                _LOGGER.error(
                    "Failed to start reauthentication flow: %s. User must reconfigure manually.", 
                    reauth_error
                )
                self._reauth_in_progress = False
                self._reauth_flow_started = False
                
                # Fallback: create a more urgent notification
                try:
                    self.hass.async_create_task(
                        self.hass.services.async_call(
                            "persistent_notification",
                            "create",
                            {
                                "title": "⚠️ Tado X - Riautenticazione Necessaria",
                                "message": (
                                    "L'autenticazione con Tado X è scaduta.\n\n"
                                    "**Azione richiesta:**\n"
                                    "Vai in **Impostazioni** → **Dispositivi e servizi** → **Tado X** "
                                    "e rimuovi l'integrazione, poi aggiungila nuovamente.\n\n"
                                    "I tuoi dispositivi dovranno essere riconfigurati."
                                ),
                                "notification_id": "tado_x_auth_issue"
                            }
                        )
                    )
                except Exception as notif_err:
                    _LOGGER.error("Failed to create fallback notification: %s", notif_err)
            
        except Exception as e:
            _LOGGER.error("Failed to handle token refresh failure: %s", e)
    
    @callback
    def _scheduled_token_refresh(self, _now) -> None:
        """Perform scheduled token refresh (callback for async_track_point_in_time)."""
        self.hass.async_create_task(self._async_token_refresh())
    
    def _schedule_token_refresh_at(self, when: datetime) -> None:
        """Schedule a token refresh at a specific time."""
        # Cancel any existing scheduled refresh
        if self._token_refresh_unsub:
            self._token_refresh_unsub()
            self._token_refresh_unsub = None
        
        # Schedule new refresh
        self._token_refresh_unsub = async_track_point_in_time(
            self.hass,
            self._scheduled_token_refresh,
            when
        )
    
    async def _async_token_refresh(self) -> None:
        """Perform async token refresh.
        
        This is called by the scheduled token refresh task.
        IMPORTANT: We must call _refresh_access_token() directly, NOT _ensure_authenticated(),
        because _ensure_authenticated() will skip the refresh if the token is still valid.
        The whole point of scheduled refresh is to FORCE a refresh before the token expires.
        """
        try:
            _LOGGER.info("Performing scheduled token refresh")
            
            # Check if we have a refresh token
            if not self.api._refresh_token:
                _LOGGER.error("No refresh token available for scheduled refresh!")
                return
            
            # CRITICAL: Call _refresh_access_token directly to FORCE the refresh
            # Do NOT call _ensure_authenticated() because it skips refresh if token is still valid!
            await self.api._refresh_access_token()
            _LOGGER.info("Scheduled token refresh completed successfully")
            
            # Note: The next refresh is already scheduled by _on_token_refreshed callback
            # which is called by _refresh_access_token after successful refresh
            
        except Exception as e:
            _LOGGER.error("Scheduled token refresh failed: %s", e)
            
            # If refresh failed but token is still valid, schedule another attempt
            if self.api._token_expires_at:
                time_until_expiry = (self.api._token_expires_at - datetime.now()).total_seconds()
                if time_until_expiry > 60:
                    # Try again in 30 seconds
                    retry_time = datetime.now() + timedelta(seconds=30)
                    _LOGGER.warning("Token still valid for %.0f seconds, retrying refresh at %s", 
                                  time_until_expiry, retry_time)
                    self._schedule_token_refresh_at(retry_time)

