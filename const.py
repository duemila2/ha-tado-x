"""Constants for the Tado X integration."""

DOMAIN = "tado_x"

# Configuration keys
CONF_USERNAME = "username"
CONF_PASSWORD = "password"

# Public Tado API credentials (from official documentation)
DEFAULT_CLIENT_ID = "1bb50063-6b0c-4d11-bd99-387f4a91cc46"

# Web App credentials (from site analysis) - uses authorization_code flow
# This client ID generates tokens with tado_client_id="tado-web-app"
# which has better rate limits than "tado-device-linking"
WEB_APP_CLIENT_ID = "af44f89e-ae86-4ebe-905f-6bf759cf6473"

# OAuth2 Configuration - Device Code Flow (for device-linking)
OAUTH2_DEVICE_CODE_URL = "https://login.tado.com/oauth2/device_authorize"
OAUTH2_TOKEN_URL = "https://login.tado.com/oauth2/token"

# OAuth2 Configuration - Authorization Code Flow with PKCE (for web app)
OAUTH2_AUTHORIZE_URL = "https://login.tado.com/oauth2/authorize"
OAUTH2_REDIRECT_URI = "https://app.tado.com/it/auth/authorize"

# API Configuration
API_BASE_URL = "https://hops.tado.com"  # Sito web usa hops.tado.com
API_VERSION = "v2"

# Update intervals
UPDATE_INTERVAL = 60  # seconds

# Token refresh retry configuration
TOKEN_REFRESH_MAX_RETRIES = 3  # Maximum number of retry attempts
TOKEN_REFRESH_RETRY_DELAY = 5  # Initial retry delay in seconds
TOKEN_REFRESH_BACKOFF_MULTIPLIER = 2  # Exponential backoff multiplier

# Rate limiting (HTTP 429) retry configuration
RATE_LIMIT_MAX_RETRIES = 5  # Maximum number of retry attempts for 429 errors
RATE_LIMIT_INITIAL_DELAY = 10  # Initial retry delay in seconds
RATE_LIMIT_BACKOFF_MULTIPLIER = 2  # Exponential backoff multiplier
RATE_LIMIT_MAX_DELAY = 300  # Maximum delay between retries (5 minutes)

# Device types
DEVICE_TYPE_SMART_THERMOSTAT = "SMART_THERMOSTAT"
DEVICE_TYPE_VALVE = "VALVE"

# Temperature offset limits
MIN_TEMPERATURE_OFFSET = -3.0
MAX_TEMPERATURE_OFFSET = 3.0
