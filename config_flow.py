"""Config flow for Tado X integration."""
import logging
from typing import Any, Dict, Optional
import asyncio
import aiohttp
import ssl
import base64
import json
from datetime import datetime, timedelta

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import config_validation as cv
from homeassistant.exceptions import HomeAssistantError

from .const import (
    DOMAIN,
    WEB_APP_CLIENT_ID,
    OAUTH2_TOKEN_URL,
)
from .auth import auto_authenticate

_LOGGER = logging.getLogger(__name__)


def _create_ssl_context():
    """Create SSL context in a thread to avoid blocking the event loop."""
    ssl_context = ssl.create_default_context()
    ssl_context.check_hostname = False
    ssl_context.verify_mode = ssl.CERT_NONE
    return ssl_context


class TadoConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Tado X."""

    VERSION = 1

    def __init__(self):
        """Initialize the config flow."""
        self.reauth_entry: Optional[ConfigEntry] = None

    async def async_step_user(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> FlowResult:
        """Handle the initial step - accept username/password for automatic auth."""
        if self._async_current_entries():
            return self.async_abort(reason="single_instance_allowed")

        errors = {}
        
        if user_input is not None:
            username = user_input.get("username", "").strip()
            password = user_input.get("password", "").strip()
            
            if not username or not password:
                errors["base"] = "missing_credentials"
            else:
                # Try to authenticate with username/password
                _LOGGER.info("Attempting automatic authentication for %s", username)
                tokens = await auto_authenticate(username, password)
                
                if tokens and tokens.get("access_token") and tokens.get("refresh_token"):
                    _LOGGER.info("Authentication successful!")
                    
                    expires_in = tokens.get("expires_in", 599)
                    
                    config_data = {
                        "username": username,
                        "password": password,
                        "access_token": tokens["access_token"],
                        "refresh_token": tokens["refresh_token"],
                        "client_id": WEB_APP_CLIENT_ID,
                        "token_expires_in": expires_in,
                        "token_expires_at": (datetime.now() + timedelta(seconds=expires_in)).isoformat(),
                    }
                    
                    return self.async_create_entry(
                        title="Tado X",
                        data=config_data,
                        options={},
                    )
                else:
                    _LOGGER.error("Authentication failed - invalid credentials or network error")
                    errors["base"] = "invalid_auth"

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({
                vol.Required("username"): str,
                vol.Required("password"): str,
            }),
            errors=errors,
            description_placeholders={
                "description": "Enter your Tado account credentials"
            },
        )

    async def async_step_reauth(self, _entry_data: Dict[str, Any]) -> FlowResult:
        """Handle reauthentication."""
        entry_id = self.context.get("entry_id")
        if entry_id:
            self.reauth_entry = self.hass.config_entries.async_get_entry(entry_id)

        if not self.reauth_entry:
            return self.async_abort(reason="reauth_entry_not_found")

        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> FlowResult:
        """Handle reauthentication confirmation."""
        errors = {}
        
        # Pre-fill with existing credentials if available
        existing_username = self.reauth_entry.data.get("username", "")
        
        if user_input is not None:
            username = user_input.get("username", "").strip()
            password = user_input.get("password", "").strip()
            
            if not username or not password:
                errors["base"] = "missing_credentials"
            else:
                # Try to authenticate
                _LOGGER.info("Attempting reauthentication for %s", username)
                tokens = await auto_authenticate(username, password)
                
                if tokens and tokens.get("access_token") and tokens.get("refresh_token"):
                    expires_in = tokens.get("expires_in", 599)
                    
                    new_data = self.reauth_entry.data.copy()
                    new_data["username"] = username
                    new_data["password"] = password
                    new_data["access_token"] = tokens["access_token"]
                    new_data["refresh_token"] = tokens["refresh_token"]
                    new_data["client_id"] = WEB_APP_CLIENT_ID
                    new_data["token_expires_in"] = expires_in
                    new_data["token_expires_at"] = (datetime.now() + timedelta(seconds=expires_in)).isoformat()
                    
                    self.hass.config_entries.async_update_entry(
                        self.reauth_entry, data=new_data
                    )
                    self.hass.async_create_task(
                        self.hass.config_entries.async_reload(
                            self.reauth_entry.entry_id
                        )
                    )
                    return self.async_abort(reason="reauth_successful")
                else:
                    errors["base"] = "invalid_auth"

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({
                vol.Required("username", default=existing_username): str,
                vol.Required("password"): str,
            }),
            errors=errors,
            description_placeholders={
                "description": "Enter your Tado credentials to reauthenticate"
            },
        )

    async def _validate_token(self, access_token: str) -> tuple[bool, str]:
        """Validate the access token by making a test API call."""
        try:
            loop = asyncio.get_event_loop()
            ssl_context = await loop.run_in_executor(None, _create_ssl_context)
            
            connector = aiohttp.TCPConnector(ssl=ssl_context)
            timeout = aiohttp.ClientTimeout(total=15)
            
            async with aiohttp.ClientSession(
                connector=connector, 
                timeout=timeout
            ) as session:
                headers = {
                    "Authorization": f"Bearer {access_token}",
                    "Accept": "application/json, text/plain, */*",
                    "Origin": "https://app.tado.com",
                    "Referer": "https://app.tado.com/",
                    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
                    "x-amzn-trace-id": "tado=webapp-release/v3833",
                }
                
                # Test the token with /me endpoint
                async with session.get(
                    "https://my.tado.com/api/v2/me?ngsw-bypass=true",
                    headers=headers
                ) as response:
                    if response.status == 200:
                        data = await response.json()
                        homes = data.get("homes", [])
                        _LOGGER.info("Token valid! Found %d homes", len(homes))
                        return True, f"Found {len(homes)} homes"
                    elif response.status == 401:
                        return False, "Token expired or invalid"
                    elif response.status == 429:
                        # Rate limited but token might be valid
                        _LOGGER.warning("Rate limited during validation, assuming token is valid")
                        return True, "Rate limited but assuming valid"
                    else:
                        response_text = await response.text()
                        return False, f"API error: {response.status}"
                        
        except Exception as e:
            _LOGGER.error("Error validating token: %s", e)
            return False, str(e)


class CannotConnect(HomeAssistantError):
    """Error to indicate we cannot connect."""


class InvalidAuth(HomeAssistantError):
    """Error to indicate there is invalid auth."""
