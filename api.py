"""API client for Tado X integration."""
import logging
from typing import Any, Dict, List, Optional
import aiohttp
import asyncio
from datetime import datetime, timedelta

from .const import (
    API_BASE_URL,
    API_VERSION,
    OAUTH2_DEVICE_CODE_URL,
    OAUTH2_TOKEN_URL,
    WEB_APP_CLIENT_ID,
    MIN_TEMPERATURE_OFFSET,
    MAX_TEMPERATURE_OFFSET,
    TOKEN_REFRESH_MAX_RETRIES,
    TOKEN_REFRESH_RETRY_DELAY,
    TOKEN_REFRESH_BACKOFF_MULTIPLIER,
    RATE_LIMIT_MAX_RETRIES,
    RATE_LIMIT_INITIAL_DELAY,
    RATE_LIMIT_BACKOFF_MULTIPLIER,
    RATE_LIMIT_MAX_DELAY,
)

_LOGGER = logging.getLogger(__name__)


class TadoApiClient:
    """API client for Tado X."""

    def __init__(
        self,
        client_id: str,
        access_token: Optional[str] = None,
        refresh_token: Optional[str] = None,
    ) -> None:
        """Initialize the API client."""
        self._client_id = client_id
        self._web_app_client_id = WEB_APP_CLIENT_ID
        self._access_token: Optional[str] = access_token
        self._refresh_token: Optional[str] = refresh_token
        self._token_expires_at: Optional[datetime] = None
        self._session: Optional[aiohttp.ClientSession] = None
        # Lock to prevent simultaneous token refresh (race condition)
        # Create lock lazily to avoid issues in __init__
        self._refresh_lock: Optional[asyncio.Lock] = None
        # Track if refresh is in progress and the refresh token being used
        self._refresh_in_progress = False
        self._refresh_token_in_use: Optional[str] = None
        
        _LOGGER.info("TadoApiClient initialized with access token: %s", "***" if access_token else "None")
        _LOGGER.info("TadoApiClient initialized with refresh token: %s", "***" if refresh_token else "None")
        
        # Validate tokens on initialization
        self._validate_stored_tokens()

    def _validate_stored_tokens(self) -> None:
        """Validate stored tokens and clear invalid ones."""
        # Check if refresh token looks valid (basic format check)
        if self._refresh_token:
            # Refresh tokens are typically longer strings, check minimum length
            if len(self._refresh_token) < 20:
                _LOGGER.warning("Refresh token appears to be invalid (too short), clearing it")
                self._refresh_token = None
        
        # If we have no access token but have a refresh token, that's suspicious
        if not self._access_token and self._refresh_token:
            _LOGGER.info(
                "Access token missing but refresh token present - will attempt refresh on demand"
            )
        
        # Log final token state
        _LOGGER.info(
            "Token validation complete - access_token: %s, refresh_token: %s",
            "***" if self._access_token else "None",
            "***" if self._refresh_token else "None",
        )
        if self._token_expires_at:
            _LOGGER.info("Stored token expiration timestamp: %s", self._token_expires_at)

    async def _get_session(self) -> aiohttp.ClientSession:
        """Get or create aiohttp session."""
        if self._session is None or self._session.closed:
            if self._session and self._session.closed:
                _LOGGER.warning("Session was closed, creating a new one")
            timeout = aiohttp.ClientTimeout(total=10)  # Shorter timeout
            self._session = aiohttp.ClientSession(timeout=timeout)
        return self._session

    async def _ensure_authenticated(self) -> None:
        """Ensure we have a valid access token."""
        _LOGGER.debug("=== _ensure_authenticated CALLED ===")
        _LOGGER.debug("Has access_token: %s", "Yes" if self._access_token else "No")
        _LOGGER.debug("Has refresh_token: %s", "Yes" if self._refresh_token else "No")
        _LOGGER.debug("Token expires_at: %s", self._token_expires_at)
        
        # If we have a token with expiration info, check if it's still valid
        if self._access_token and self._token_expires_at:
            time_until_expiry = (self._token_expires_at - datetime.now()).total_seconds()
            
            if time_until_expiry > 60:  # Token is still valid for at least 1 minute
                _LOGGER.debug("Using existing valid access token (expires in %.0f seconds)", time_until_expiry)
                return
            elif time_until_expiry > 0:
                # Token expires soon but is still valid - refresh in background but use existing token
                _LOGGER.debug("Token expires soon (%.0f seconds), will refresh but using existing token", time_until_expiry)
                # Don't block on refresh - let scheduled refresh handle it
                if self._refresh_token and not self._refresh_in_progress:
                    # Schedule refresh but don't wait
                    asyncio.create_task(self._refresh_access_token())
                return
            else:
                # Token is expired
                _LOGGER.info("Access token has expired (expired %.0f seconds ago), must refresh", -time_until_expiry)
                if self._refresh_token:
                    await self._refresh_access_token()
                    _LOGGER.info("Access token refreshed successfully after expiration")
                    return
                else:
                    _LOGGER.error("Token expired and no refresh token available")
                    self._access_token = None
                    self._token_expires_at = None
                    if hasattr(self, '_on_token_refresh_failed'):
                        await self._on_token_refresh_failed()
                    raise Exception("No valid access token available - please reconfigure the integration")
        
        # If we have a refresh token but no valid access token, try to refresh
        if self._refresh_token:
            _LOGGER.info("No valid access token but refresh token available, attempting refresh")
            await self._refresh_access_token()
            _LOGGER.info("Access token refreshed successfully")
            return
        
        # If we have an access token but no expiration info, assume it's valid for now
        if self._access_token:
            _LOGGER.debug("Using access token without expiration info")
            return
            
        # No valid token available
        _LOGGER.error("No valid access token available - integration needs to be reconfigured")
        if hasattr(self, '_on_token_refresh_failed'):
            coordinator = getattr(self, '_coordinator', None)
            if coordinator:
                reauth_in_progress = getattr(coordinator, '_reauth_in_progress', False)
                if reauth_in_progress:
                    _LOGGER.debug("Reauthentication already in progress, skipping callback")
                    raise Exception("No valid access token available - please reconfigure the integration")
            await self._on_token_refresh_failed()
        raise Exception("No valid access token available - please reconfigure the integration")

    def _is_temporary_error(self, error: Exception) -> bool:
        """Check if an error is temporary and should be retried."""
        error_str = str(error).lower()
        # Network errors, timeouts, and connection issues are temporary
        temporary_keywords = [
            "timeout",
            "connection",
            "network",
            "dns",
            "temporarily",
            "unavailable",
            "failed to connect",
            "name resolution",
            "ssl",
            "certificate",
            "cannot connect",
            "contacting dns",
            "timed out",
            "connection reset",
            "connection refused",
            "unreachable",
        ]
        return any(keyword in error_str for keyword in temporary_keywords)
    
    def _is_permanent_auth_error(self, error: Exception) -> bool:
        """Check if an error indicates the refresh token is permanently invalid."""
        error_str = str(error).lower()
        # Only treat as permanent if it's clearly an authentication/token issue
        # Be more conservative - only treat as permanent if we're absolutely sure
        permanent_keywords = [
            "invalid_grant",
            "invalid_client",
            "refresh_token is invalid",
            "refresh token is invalid",
            "token not found",
            "invalid token",
            "invalid_request",  # Only if it's about the token itself
        ]
        # Must contain authentication keywords AND not be a temporary error
        has_auth_error = any(keyword in error_str for keyword in permanent_keywords)
        is_temp = self._is_temporary_error(error)
        
        # Additional check: if it's a network/connection error, it's temporary even if it has auth keywords
        if is_temp:
            return False
        
        # Only return True if we have clear auth error AND it's not temporary
        return has_auth_error

    async def _refresh_access_token(self, retry_count: int = 0) -> None:
        """Refresh access token using refresh token with retry logic for temporary errors.
        
        Uses a lock to prevent simultaneous refresh attempts (race condition).
        """
        # Initialize lock if not already created (lazy initialization)
        if self._refresh_lock is None:
            self._refresh_lock = asyncio.Lock()
        
        # Use lock to prevent simultaneous refresh attempts
        async with self._refresh_lock:
            # Check if token was already refreshed by another call
            if self._access_token and self._token_expires_at:
                time_until_expiry = (self._token_expires_at - datetime.now()).total_seconds()
                if time_until_expiry > 60:  # Token is still valid for at least 1 minute
                    _LOGGER.debug("Token already refreshed by another call, skipping refresh (expires in %.0f seconds)", time_until_expiry)
                    return
            
            _LOGGER.info("=== _refresh_access_token CALLED (attempt %d) ===", retry_count + 1)
            _LOGGER.debug("Has refresh token: %s", "Yes" if self._refresh_token else "No")
            
            if not self._refresh_token:
                _LOGGER.error("No refresh token available in _refresh_access_token")
                raise Exception("No refresh token available")
            
            # Mark refresh as in progress and store the refresh token being used
            refresh_token_to_use = self._refresh_token
            self._refresh_in_progress = True
            self._refresh_token_in_use = refresh_token_to_use
            
            try:
                await self._do_refresh_access_token(retry_count, refresh_token_to_use)
            finally:
                self._refresh_in_progress = False
                self._refresh_token_in_use = None
    
    async def _do_refresh_access_token(self, retry_count: int, refresh_token_to_use: str) -> None:
        """Internal method to perform the actual token refresh."""
        session = await self._get_session()
        
        refresh_data = {
            "client_id": self._client_id,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token_to_use,  # Use the token captured at start of refresh
        }

        _LOGGER.info("Attempting token refresh with client_id: %s (attempt %d/%d)", 
                    self._client_id, retry_count + 1, TOKEN_REFRESH_MAX_RETRIES + 1)
        _LOGGER.debug("Refresh token (first 10 chars): %s", refresh_token_to_use[:10] if refresh_token_to_use else "None")

        try:
            async with session.post(
                OAUTH2_TOKEN_URL,
                data=refresh_data,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            ) as response:
                response_text = await response.text()
                _LOGGER.debug("Refresh token response: %s - %s", response.status, response_text)

                if response.status == 400:
                    # Handle specific OAuth2 errors
                    try:
                        error_data = await response.json()
                    except aiohttp.ContentTypeError as json_error:
                        _LOGGER.error(
                            "Failed to parse error response as JSON: %s - body: %s",
                            json_error,
                            response_text,
                        )
                        raise Exception(
                            f"Refresh token request failed (temporary?): {response.status} - {response_text}"
                        ) from json_error

                    error_type = error_data.get("error")
                    error_description = error_data.get("error_description", "")

                    if error_type == "invalid_grant":
                        _LOGGER.error("=== REFRESH TOKEN INVALID (invalid_grant) ===")
                        _LOGGER.error("Error description: %s", error_description)
                        
                        # CRITICAL: Check if this might be a race condition
                        # If the refresh token we used is different from the current one, 
                        # it means another refresh succeeded and this is a race condition
                        if self._refresh_token != refresh_token_to_use:
                            _LOGGER.warning("Refresh token changed during refresh - this was a race condition!")
                            _LOGGER.warning("Current refresh token: %s (first 10 chars)", 
                                          self._refresh_token[:10] if self._refresh_token else "None")
                            _LOGGER.warning("Refresh token we used: %s (first 10 chars)", 
                                          refresh_token_to_use[:10] if refresh_token_to_use else "None")
                            _LOGGER.info("Another refresh succeeded - this error can be ignored")
                            # Token was already refreshed by another call - return successfully
                            return
                        
                        # Check if token was refreshed while we were waiting
                        if self._access_token and self._token_expires_at:
                            time_until_expiry = (self._token_expires_at - datetime.now()).total_seconds()
                            if time_until_expiry > 60:
                                _LOGGER.warning("Token was refreshed by another call during this refresh attempt")
                                _LOGGER.info("This invalid_grant error can be ignored - token is valid")
                                return
                        
                        # This is a real permanent error - clear tokens
                        _LOGGER.error("This is a permanent error - will trigger reauthentication")
                        self._refresh_token = None
                        self._access_token = None
                        self._token_expires_at = None
                        _LOGGER.info("Cleared invalid tokens from API client")
                        # Notify coordinator BEFORE raising exception so it can trigger reauth
                        if hasattr(self, '_on_token_refresh_failed'):
                            _LOGGER.info("Calling _on_token_refresh_failed callback to trigger reauthentication...")
                            try:
                                await self._on_token_refresh_failed()
                                _LOGGER.info("✅ _on_token_refresh_failed callback completed successfully")
                            except Exception as callback_error:
                                _LOGGER.error("❌ Error in token refresh failed callback: %s", callback_error)
                                _LOGGER.error("Error type: %s", type(callback_error).__name__)
                                import traceback
                                _LOGGER.error("Traceback: %s", traceback.format_exc())
                        else:
                            _LOGGER.error("⚠️ _on_token_refresh_failed callback not available - reauthentication will not be triggered automatically!")
                        raise Exception(f"Refresh token is invalid: {error_description}")
                    if error_type == "invalid_client":
                        _LOGGER.error("Invalid client ID: %s", error_description)
                        # This is a permanent error - don't retry
                        raise Exception(f"Invalid client ID: {error_description}")

                    _LOGGER.error(
                        "OAuth2 error during refresh: %s - %s", error_type, error_description
                    )
                    # Some OAuth2 errors might be temporary (e.g., server errors)
                    if error_type in ["temporarily_unavailable", "server_error"]:
                        raise Exception(
                            f"Temporary OAuth2 error: {error_type} - {error_description}"
                        )
                    # Treat other OAuth errors as permanent
                    raise Exception(f"OAuth2 error: {error_type} - {error_description}")
                
                elif response.status in [500, 502, 503, 504]:
                    # Server errors - retry
                    _LOGGER.warning("Server error during token refresh: %s - %s", response.status, response_text)
                    raise Exception(f"Server error (temporary): {response.status} - {response_text}")
                
                elif response.status != 200:
                    _LOGGER.error("Refresh token request failed: %s - %s", response.status, response_text)
                    # Log full response headers for debugging
                    _LOGGER.debug("Response headers: %s", response.headers)
                    # Treat unknown errors as potentially temporary
                    raise Exception(f"Refresh token request failed (temporary?): {response.status} - {response_text}")
                
                token_data = await response.json()
                self._access_token = token_data["access_token"]

                # Check if we got a new refresh token
                # IMPORTANT: Always preserve the refresh token - if Tado doesn't send a new one,
                # we MUST keep the existing one. Losing the refresh token means we lose the ability
                # to automatically refresh tokens.
                new_refresh_token = token_data.get("refresh_token")
                if new_refresh_token:
                    self._refresh_token = new_refresh_token
                    _LOGGER.info(
                        "New refresh token received (length: %d) - will be saved", len(new_refresh_token)
                    )
                else:
                    # Tado didn't send a new refresh token - keep the existing one
                    # This is critical - we MUST NOT lose the refresh token
                    if self._refresh_token:
                        _LOGGER.info(
                            "No new refresh token received - preserving existing refresh token (length: %d)",
                            len(self._refresh_token)
                        )
                    else:
                        _LOGGER.warning(
                            "No new refresh token received AND no existing refresh token available!"
                        )

                expires_in = token_data.get("expires_in", 3599)
                now = datetime.now()
                actual_expiry = now + timedelta(seconds=expires_in)
                # Use a conservative buffer: refresh 10 minutes before expiry (or 20% if token lifetime is very short)
                # This ensures tokens are refreshed well before expiry without being too aggressive
                # For tokens that last 10 minutes (600s), refresh at 8 minutes (480s remaining)
                # For tokens that last 1 hour (3600s), refresh at 50 minutes (3000s remaining)
                buffer_seconds = min(600, max(120, int(expires_in * 0.2)))  # 10 min max, 2 min min, or 20% of lifetime
                buffered_expiry = actual_expiry - timedelta(seconds=buffer_seconds)
                self._token_expires_at = buffered_expiry

                _LOGGER.info(
                    "Access token refreshed successfully; expires at %s (will refresh at %s, %d seconds before actual expiry)",
                    actual_expiry.isoformat(),
                    buffered_expiry.isoformat(),
                    buffer_seconds,
                )

                # Notify coordinator to save updated tokens
                # CRITICAL: Always pass the refresh token (even if unchanged) to ensure it's saved
                # Losing the refresh token means losing automatic token refresh capability
                refresh_token_to_save = self._refresh_token
                if not refresh_token_to_save:
                    _LOGGER.error("⚠️ WARNING: No refresh token available to save! This will break automatic token refresh!")
                
                if hasattr(self, '_on_token_refreshed'):
                    await self._on_token_refreshed(
                        self._access_token,
                        refresh_token_to_save,  # Always pass refresh token (even if unchanged)
                        expires_in,
                    )
                
        except Exception as e:
            _LOGGER.error("=== EXCEPTION IN _do_refresh_access_token ===")
            _LOGGER.error("Exception type: %s", type(e).__name__)
            _LOGGER.error("Exception message: %s", str(e))
            _LOGGER.error("Is temporary error: %s", self._is_temporary_error(e))
            _LOGGER.error("Is permanent auth error: %s", self._is_permanent_auth_error(e))
            
            # Check if this is a temporary error and we should retry
            if self._is_temporary_error(e) and retry_count < TOKEN_REFRESH_MAX_RETRIES:
                retry_delay = TOKEN_REFRESH_RETRY_DELAY * (TOKEN_REFRESH_BACKOFF_MULTIPLIER ** retry_count)
                _LOGGER.warning("Temporary error during token refresh (attempt %d/%d): %s. Retrying in %d seconds...", 
                               retry_count + 1, TOKEN_REFRESH_MAX_RETRIES + 1, e, retry_delay)
                await asyncio.sleep(retry_delay)
                # Retry the refresh with the same token
                await self._do_refresh_access_token(retry_count + 1, refresh_token_to_use)
                return
            else:
                # Permanent error or max retries exceeded
                # Check if token was refreshed by another call before failing
                if self._access_token and self._token_expires_at:
                    time_until_expiry = (self._token_expires_at - datetime.now()).total_seconds()
                    if time_until_expiry > 60:
                        _LOGGER.warning("Token was refreshed by another call - ignoring error")
                        return
                
                _LOGGER.error("Failed to refresh access token after %d attempts: %s", retry_count + 1, e)
                # If this is a permanent auth error and callback wasn't called yet, call it now
                if self._is_permanent_auth_error(e) and hasattr(self, '_on_token_refresh_failed'):
                    _LOGGER.error("Permanent auth error detected - calling _on_token_refresh_failed as fallback")
                    try:
                        await self._on_token_refresh_failed()
                    except Exception as callback_error:
                        _LOGGER.error("Error in fallback callback: %s", callback_error)
                raise

    async def _authenticate(self) -> None:
        """Authenticate with Tado API using Device Code flow according to official documentation."""
        session = await self._get_session()
        
        # Step 1: Initiate device code flow
        device_data = {
            "client_id": self._client_id,
            "scope": "offline_access",  # Request refresh token
        }

        try:
            # Add timeout to device code request
            timeout = aiohttp.ClientTimeout(total=10)
            async with session.post(OAUTH2_DEVICE_CODE_URL, params=device_data, timeout=timeout) as response:
                if response.status != 200:
                    raise Exception(f"Device code request failed: {response.status}")
                
                device_response = await response.json()
                device_code = device_response["device_code"]
                user_code = device_response["user_code"]
                verification_uri = device_response["verification_uri"]
                verification_uri_complete = device_response["verification_uri_complete"]
                interval = device_response.get("interval", 5)
                expires_in = device_response.get("expires_in", 300)
                
                _LOGGER.info("Device Code obtained. Please visit: %s", verification_uri_complete)
                _LOGGER.info("User code: %s", user_code)
                
                # Step 2: Poll for token
                token_data = {
                    "client_id": self._client_id,
                    "device_code": device_code,
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                }
                
                # Poll for token with proper interval
                max_attempts = expires_in // interval  # Based on expires_in from device code
                for attempt in range(max_attempts):
                    await asyncio.sleep(interval)
                    
                    # Add timeout to token request
                    timeout = aiohttp.ClientTimeout(total=10)
                    async with session.post(OAUTH2_TOKEN_URL, params=token_data, timeout=timeout) as token_response:
                        if token_response.status == 200:
                            token_result = await token_response.json()
                            self._access_token = token_result["access_token"]
                            self._refresh_token = token_result.get("refresh_token")
                            expires_in = token_result.get("expires_in", 3599)  # 10 minutes default
                            self._token_expires_at = datetime.now() + timedelta(seconds=expires_in - 60)
                            
                            _LOGGER.info("Successfully authenticated with Tado API")
                            _LOGGER.debug("Token expires at: %s", self._token_expires_at)
                            return
                        elif token_response.status == 400:
                            error_data = await token_response.json()
                            error = error_data.get("error", "unknown")
                            
                            if error == "authorization_pending":
                                _LOGGER.debug("Authorization pending, waiting... (attempt %d/%d)", 
                                            attempt + 1, max_attempts)
                                continue
                            elif error == "slow_down":
                                interval += 5
                                _LOGGER.debug("Slow down requested, increasing interval to %s", interval)
                                continue
                            elif error == "access_denied":
                                raise Exception("User denied the authorization request")
                            elif error == "expired_token":
                                raise Exception("Device code expired, please try again")
                            else:
                                raise Exception(f"Token request failed: {error}")
                        else:
                            raise Exception(f"Token request failed: {token_response.status}")
                
                raise Exception("Authentication timeout - please try again")
                
        except Exception as e:
            _LOGGER.error("Failed to authenticate with Tado API: %s", e)
            raise

    async def _make_request(
        self, method: str, endpoint: str, retry_count: int = 0, **kwargs
    ) -> Dict[str, Any]:
        """Make an authenticated request to the Tado API with rate limit handling."""
        _LOGGER.info("Making API request: %s %s", method, endpoint)
        
        try:
            await self._ensure_authenticated()
            _LOGGER.debug("Authentication successful")
        except Exception as e:
            _LOGGER.error("Authentication failed: %s", e)
            raise Exception(f"Authentication failed: {e}")
        
        session = await self._get_session()
        
        # Aggiungi ngsw-bypass=true se non già presente
        if "ngsw-bypass=true" not in endpoint:
            separator = "&" if "?" in endpoint else "?"
            endpoint = f"{endpoint}{separator}ngsw-bypass=true"
        
        # Costruisci URL in base al tipo di endpoint
        if endpoint.startswith("homes/"):
            # Endpoint del sito web - usa hops.tado.com
            url = f"{API_BASE_URL}/{endpoint}"
        elif endpoint.startswith("me"):
            # Endpoint /me usa my.tado.com
            url = f"https://my.tado.com/api/v2/{endpoint}"
        else:
            # Altri endpoint
            url = f"{API_BASE_URL}/{API_VERSION}/{endpoint}"
        
        # Aggiungi header come la web app per evitare rate limiting
        headers = kwargs.get("headers", {})
        headers.update({
            "Authorization": f"Bearer {self._access_token}",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "it-IT,it;q=0.9,en-US;q=0.8,en;q=0.7,fr;q=0.6",
            "Origin": "https://app.tado.com",
            "Referer": "https://app.tado.com/",
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36",
            "x-amzn-trace-id": "tado=webapp-release/v3833",
        })
        
        kwargs["headers"] = headers

        try:
            # Add timeout to the request
            timeout = aiohttp.ClientTimeout(total=10)
            async with session.request(method, url, timeout=timeout, **kwargs) as response:
                # Handle rate limiting (429)
                if response.status == 429:
                    if retry_count >= RATE_LIMIT_MAX_RETRIES:
                        _LOGGER.error("Rate limit exceeded after %d retries for %s %s", retry_count, method, endpoint)
                        raise Exception(f"API request failed: Rate limit exceeded after {retry_count} retries")
                    
                    # Calculate delay - prefer Retry-After header if available
                    retry_after = response.headers.get("Retry-After")
                    if retry_after:
                        try:
                            delay = int(retry_after)
                        except ValueError:
                            delay = RATE_LIMIT_INITIAL_DELAY * (RATE_LIMIT_BACKOFF_MULTIPLIER ** retry_count)
                    else:
                        # Exponential backoff
                        delay = RATE_LIMIT_INITIAL_DELAY * (RATE_LIMIT_BACKOFF_MULTIPLIER ** retry_count)
                    
                    # Cap the delay at maximum
                    delay = min(delay, RATE_LIMIT_MAX_DELAY)
                    
                    _LOGGER.warning(
                        "Rate limited (429) on %s %s - waiting %d seconds before retry %d/%d",
                        method, endpoint, delay, retry_count + 1, RATE_LIMIT_MAX_RETRIES
                    )
                    
                    await asyncio.sleep(delay)
                    
                    # Retry the request recursively
                    return await self._make_request(method, endpoint, retry_count + 1, **kwargs)
                
                if response.status == 401:
                    # Token expired or invalid - try to refresh first
                    response_text = await response.text()
                    _LOGGER.warning("Received 401 - token may have expired, attempting refresh")
                    
                    # Try to refresh the token if we have a refresh token
                    if self._refresh_token:
                        try:
                            _LOGGER.info("Attempting automatic token refresh after 401 error")
                            await self._refresh_access_token()
                            _LOGGER.info("Token refreshed successfully after 401, retrying request")
                            
                            # Retry the request with the new token
                            headers["Authorization"] = f"Bearer {self._access_token}"
                            kwargs["headers"] = headers
                            
                            # Retry the request
                            timeout = aiohttp.ClientTimeout(total=10)
                            async with session.request(method, url, timeout=timeout, **kwargs) as retry_response:
                                if retry_response.status in (200, 201, 202):
                                    result = await retry_response.json()
                                    _LOGGER.info("API request successful after token refresh, response size: %s", len(str(result)))
                                    return result
                                elif retry_response.status == 204:
                                    _LOGGER.info("API request successful after token refresh: 204 No Content")
                                    return {}
                                elif retry_response.status == 401:
                                    # Still 401 after refresh - might be a real auth issue
                                    _LOGGER.error("Still getting 401 after token refresh")
                                    # Don't clear tokens immediately - might be a server issue
                                    raise Exception("Authentication failed - received 401 after token refresh")
                                elif retry_response.status == 429:
                                    # Rate limited after token refresh - retry with rate limit handling
                                    _LOGGER.warning("Rate limited after token refresh, will retry with backoff")
                                    return await self._make_request(method, endpoint, retry_count, **kwargs)
                                else:
                                    _LOGGER.error("API request failed after token refresh with status %s", retry_response.status)
                                    raise Exception(f"API request failed: {retry_response.status}")
                        except Exception as refresh_error:
                            # Check if it's a permanent error
                            if self._is_permanent_auth_error(refresh_error):
                                _LOGGER.error("Refresh token is invalid after 401: %s", refresh_error)
                                # Permanent error - callback will handle token clearing
                                raise Exception("Authentication failed - refresh token invalid, please reconfigure the integration")
                            else:
                                # Temporary error - raise the error but don't clear tokens
                                _LOGGER.warning("Token refresh failed (temporary error?) after 401: %s", refresh_error)
                                raise Exception(f"Authentication failed - token refresh error: {refresh_error}")
                    else:
                        # No refresh token available
                        _LOGGER.error("No refresh token available to refresh after 401")
                        if hasattr(self, '_on_token_refresh_failed'):
                            await self._on_token_refresh_failed()
                        raise Exception("Authentication failed - token expired and no refresh token, please reconfigure the integration")
                # Treat common success codes
                elif response.status in (200, 201, 202):
                    result = await response.json()
                    _LOGGER.info("API request successful, response size: %s", len(str(result)))
                    return result
                elif response.status == 204:
                    _LOGGER.info("API request successful: 204 No Content")
                    return {}
                else:
                    _LOGGER.error("API request failed with status %s", response.status)
                    raise Exception(f"API request failed: {response.status}")
                
        except Exception as e:
            _LOGGER.error("API request failed: %s", e)
            raise

    async def async_test_connection(self) -> bool:
        """Test the connection to Tado API."""
        try:
            await self._authenticate()
            return True
        except Exception as e:
            _LOGGER.error("Connection test failed: %s", e)
            return False

    async def async_get_home_data(self) -> Optional[Dict[str, Any]]:
        """Get home data from Tado API."""
        try:
            return await self._make_request("GET", "me")
        except Exception as e:
            _LOGGER.error("Failed to get home data: %s", e)
            return None

    async def async_get_homes(self) -> List[Dict[str, Any]]:
        """Get list of homes from /me endpoint."""
        try:
            data = await self._make_request("GET", "me")
            homes = data.get("homes", []) if isinstance(data, dict) else []
            _LOGGER.info("Found %d homes", len(homes))
            for home in homes:
                _LOGGER.debug("Home ID: %s, Name: %s", home.get("id"), home.get("name"))
            return homes
        except Exception as e:
            _LOGGER.error("Failed to get homes: %s", e)
            return []

    async def async_get_rooms(self, home_id: int) -> List[Dict[str, Any]]:
        """Get rooms for Tado X devices."""
        try:
            data = await self._make_request("GET", f"homes/{home_id}/rooms?ngsw-bypass=true")
            rooms = data if isinstance(data, list) else []
            _LOGGER.info("Found %d rooms for home %s", len(rooms), home_id)
            for room in rooms:
                _LOGGER.debug("Room ID: %s, Name: %s", room.get("id"), room.get("name"))
            return rooms
        except Exception as e:
            _LOGGER.error("Failed to get rooms: %s", e)
            return []

    async def async_get_zones(self, home_id: int) -> List[Dict[str, Any]]:
        """Get zones for a specific home."""
        try:
            data = await self._make_request("GET", f"homes/{home_id}/zones")
            zones = data if isinstance(data, list) else []
            _LOGGER.info("Found %d zones for home %s", len(zones), home_id)
            for zone in zones:
                _LOGGER.debug("Zone ID: %s, Name: %s, Type: %s", 
                             zone.get("id"), zone.get("name"), zone.get("type"))
            return zones
        except Exception as e:
            _LOGGER.error("Failed to get zones: %s", e)
            return []

    async def async_get_zone_state(self, home_id: int, zone_id: int) -> Optional[Dict[str, Any]]:
        """Get current state of a zone."""
        try:
            return await self._make_request("GET", f"homes/{home_id}/zones/{zone_id}/state")
        except Exception as e:
            _LOGGER.error("Failed to get zone state: %s", e)
            return None

    async def async_get_devices(self, home_id: int) -> List[Dict[str, Any]]:
        """Get devices for a specific home."""
        try:
            data = await self._make_request("GET", f"homes/{home_id}/devices")
            devices = data if isinstance(data, list) else []
            _LOGGER.info("Found %d devices for home %s", len(devices), home_id)
            for device in devices:
                _LOGGER.debug("Device ID: %s, Type: %s, Serial: %s", 
                             device.get("id"), device.get("deviceType"), device.get("serialNo"))
            return devices
        except Exception as e:
            _LOGGER.error("Failed to get devices: %s", e)
            return []

    async def async_get_rooms_and_devices(self, home_id: int) -> Dict[str, Any]:
        """Get all rooms and devices for a home using the correct endpoint."""
        try:
            data = await self._make_request(
                "GET", f"homes/{home_id}/roomsAndDevices?ngsw-bypass=true"
            )
            _LOGGER.info("Retrieved roomsAndDevices data for home %s", home_id)
            return data if isinstance(data, dict) else {}
        except Exception as e:
            _LOGGER.error("Failed to get roomsAndDevices: %s", e)
            return {}

    async def async_try_get_room_devices(self, home_id: int, room_id: int) -> List[Dict[str, Any]]:
        """Get devices for a specific room using the roomsAndDevices endpoint."""
        try:
            # First try the main roomsAndDevices endpoint
            data = await self.async_get_rooms_and_devices(home_id)
            if not data:
                _LOGGER.info("No roomsAndDevices data available for home %s", home_id)
                return []
            
            # Look for devices in this room
            devices = []
            
            # Check if data has rooms array (roomsAndDevices structure)
            if "rooms" in data and isinstance(data["rooms"], list):
                for room in data["rooms"]:
                    # roomsAndDevices uses roomId, not id
                    if room.get("roomId") == room_id:
                        # Found our room, extract devices
                        room_devices = room.get("devices", [])
                        if room_devices:
                            devices.extend(room_devices)
                            _LOGGER.debug("Found %d devices for room %s in roomsAndDevices", len(room_devices), room_id)
                        break
            
            if devices:
                _LOGGER.info("Found %d devices for room %s via roomsAndDevices", len(devices), room_id)
                return devices
            else:
                _LOGGER.info("No devices found for room %s in roomsAndDevices", room_id)
                return []
            
        except Exception as e:
            _LOGGER.error("Failed to get devices for room %s: %s", room_id, e)
            return []

    async def async_set_temperature_offset(
        self, home_id: int, device_id: str, offset: float
    ) -> bool:
        """Set temperature offset for a Tado X device."""
        if not MIN_TEMPERATURE_OFFSET <= offset <= MAX_TEMPERATURE_OFFSET:
            raise ValueError(f"Offset must be between {MIN_TEMPERATURE_OFFSET} and {MAX_TEMPERATURE_OFFSET}")
        
        try:
            data = {"temperatureOffset": offset}
            await self._make_request(
                "PATCH",
                f"homes/{home_id}/roomsAndDevices/devices/{device_id}?ngsw-bypass=true",
                json=data,
            )
            _LOGGER.info("Successfully set temperature offset to %s for device %s", offset, device_id)
            return True
        except Exception as e:
            _LOGGER.error("Failed to set temperature offset: %s", e)
            return False

    async def async_set_temperature_offset_by_room(
        self, home_id: int, room_id: int, offset: float
    ) -> bool:
        """Fallback: try to set temperature offset addressing the room directly.

        Tries several endpoints used by the web app in case device serial cannot be resolved.
        """
        if not MIN_TEMPERATURE_OFFSET <= offset <= MAX_TEMPERATURE_OFFSET:
            raise ValueError(
                f"Offset must be between {MIN_TEMPERATURE_OFFSET} and {MAX_TEMPERATURE_OFFSET}"
            )
        candidates = [
            f"homes/{home_id}/roomsAndDevices/rooms/{room_id}?ngsw-bypass=true",
            f"homes/{home_id}/rooms/{room_id}?ngsw-bypass=true",
        ]
        payload = {"temperatureOffset": offset}
        for path in candidates:
            try:
                await self._make_request("PATCH", path, json=payload)
                _LOGGER.info(
                    "Successfully set temperature offset to %s for home %s room %s via %s",
                    offset,
                    home_id,
                    room_id,
                    path,
                )
                return True
            except Exception as e:
                _LOGGER.debug("Room offset PATCH failed on %s: %s", path, e)
                continue
        _LOGGER.error(
            "Failed to set temperature offset by room for home %s room %s",
            home_id,
            room_id,
        )
        return False

    async def async_close(self) -> None:
        """Close the API client."""
        if self._session:
            await self._session.close()
            self._session = None
