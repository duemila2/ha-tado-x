"""Automatic authentication for Tado X using username/password."""
import logging
import base64
import hashlib
import secrets
import re
from typing import Optional, Tuple, Dict, Any
from urllib.parse import urlencode, parse_qs, urlparse
from datetime import datetime, timedelta

import aiohttp

from .const import WEB_APP_CLIENT_ID, OAUTH2_TOKEN_URL

_LOGGER = logging.getLogger(__name__)

OAUTH2_AUTHORIZE_URL = "https://login.tado.com/oauth2/authorize"
DEFAULT_REDIRECT_URI = "https://app.tado.com/it/auth/authorize"


class TadoAuthenticator:
    """Handle automatic Tado authentication using username/password."""

    def __init__(self, username: str, password: str):
        """Initialize the authenticator."""
        self._username = username
        self._password = password
        self._client_id = WEB_APP_CLIENT_ID

    def _generate_pkce(self) -> Tuple[str, str]:
        """Generate PKCE code verifier and challenge."""
        code_verifier = secrets.token_urlsafe(32)
        code_challenge = base64.urlsafe_b64encode(
            hashlib.sha256(code_verifier.encode()).digest()
        ).decode().rstrip('=')
        return code_verifier, code_challenge

    async def authenticate(self) -> Optional[Dict[str, Any]]:
        """Perform full OAuth2 authentication flow with username/password.
        
        Returns dict with access_token, refresh_token, expires_in on success.
        Returns None on failure.
        """
        code_verifier, code_challenge = self._generate_pkce()
        state = secrets.token_urlsafe(32)

        # Build authorization URL
        auth_params = {
            'client_id': self._client_id,
            'response_type': 'code',
            'state': state,
            'code_challenge': code_challenge,
            'code_challenge_method': 'S256',
            'scope': 'home.user offline_access',
            'redirect_uri': DEFAULT_REDIRECT_URI
        }
        auth_url = f"{OAUTH2_AUTHORIZE_URL}?{urlencode(auth_params)}"

        try:
            async with aiohttp.ClientSession() as session:
                # Step 1: Get login page and extract form fields
                _LOGGER.debug("Fetching login page...")
                async with session.get(auth_url) as resp:
                    if resp.status != 200:
                        _LOGGER.error("Failed to get login page: %s", resp.status)
                        return None
                    html = await resp.text()

                # Extract all hidden input fields
                form_data = {}
                # Match both name="x" value="y" and value="y" name="x" patterns
                pattern1 = re.compile(r'<input[^>]*name="([^"]*)"[^>]*value="([^"]*)"', re.IGNORECASE)
                pattern2 = re.compile(r'<input[^>]*value="([^"]*)"[^>]*name="([^"]*)"', re.IGNORECASE)
                
                for match in pattern1.finditer(html):
                    name, value = match.groups()
                    if name and name not in ['loginId', 'password']:
                        form_data[name] = value
                
                for match in pattern2.finditer(html):
                    value, name = match.groups()
                    if name and name not in ['loginId', 'password'] and name not in form_data:
                        form_data[name] = value

                # Add credentials
                form_data['loginId'] = self._username
                form_data['password'] = self._password

                # Find form action
                form_action_match = re.search(r'<form[^>]*action="([^"]*)"', html, re.IGNORECASE)
                login_url = form_action_match.group(1) if form_action_match else '/oauth2/authorize'
                if not login_url.startswith('http'):
                    login_url = f"https://login.tado.com{login_url}"

                _LOGGER.debug("Submitting login form...")

                # Step 2: Submit login
                async with session.post(
                    login_url,
                    data=form_data,
                    allow_redirects=True,
                    headers={
                        'Content-Type': 'application/x-www-form-urlencoded',
                        'Origin': 'https://login.tado.com',
                        'Referer': auth_url
                    }
                ) as resp:
                    final_url = str(resp.url)
                    
                    # Check for authorization code in URL
                    parsed = urlparse(final_url)
                    params = parse_qs(parsed.query)
                    
                    if 'code' not in params:
                        _LOGGER.error("No authorization code received. URL: %s", final_url)
                        # Check for error
                        if 'error' in params:
                            _LOGGER.error("OAuth error: %s", params.get('error'))
                        return None
                    
                    auth_code = params['code'][0]
                    _LOGGER.info("Authorization code obtained successfully")

                # Step 3: Exchange code for tokens
                token_data = {
                    'client_id': self._client_id,
                    'grant_type': 'authorization_code',
                    'code': auth_code,
                    'redirect_uri': DEFAULT_REDIRECT_URI,
                    'code_verifier': code_verifier
                }

                _LOGGER.debug("Exchanging code for tokens...")
                async with session.post(
                    OAUTH2_TOKEN_URL,
                    data=token_data,
                    headers={'Content-Type': 'application/x-www-form-urlencoded'}
                ) as resp:
                    if resp.status != 200:
                        error_text = await resp.text()
                        _LOGGER.error("Token exchange failed: %s - %s", resp.status, error_text)
                        return None
                    
                    tokens = await resp.json()
                    _LOGGER.info("Tokens obtained successfully!")
                    
                    return {
                        'access_token': tokens.get('access_token'),
                        'refresh_token': tokens.get('refresh_token'),
                        'expires_in': tokens.get('expires_in', 599),
                        'token_type': tokens.get('token_type', 'Bearer'),
                    }

        except aiohttp.ClientError as e:
            _LOGGER.error("Network error during authentication: %s", e)
            return None
        except Exception as e:
            _LOGGER.error("Unexpected error during authentication: %s", e)
            return None


async def auto_authenticate(username: str, password: str) -> Optional[Dict[str, Any]]:
    """Convenience function to authenticate with Tado.
    
    Args:
        username: Tado account email
        password: Tado account password
        
    Returns:
        Dict with access_token, refresh_token, expires_in on success.
        None on failure.
    """
    authenticator = TadoAuthenticator(username, password)
    return await authenticator.authenticate()
