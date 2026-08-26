"""
Configuration module for the Zendesk MCP Server.

Uses pydantic-settings to load environment variables from a .env file.
All Zendesk credentials and operational limits are managed here as a
single Settings instance shared across the application.
"""

from enum import Enum

from pydantic_settings import BaseSettings, SettingsConfigDict


class AuthMode(str, Enum):
    """The resolved Zendesk authentication mode for a deployment."""

    API_TOKEN = "api_token"
    OAUTH_PKCE = "oauth_pkce"


class AuthModeConflict(Exception):
    """Raised when both API-token and public-client OAuth configuration are complete."""


class AuthNotConfigured(Exception):
    """Raised when neither API-token nor public-client OAuth configuration is complete."""


class Settings(BaseSettings):
    """
    Application settings loaded from environment variables and .env file.

    Authentication modes (pick exactly one):
      Mode 1 — API Token (simple):
        ZD_SUBDOMAIN, ZD_EMAIL, ZD_API_TOKEN

      Mode 2 — OAuth 2.0 Authorization Code + PKCE (public client, no client secret):
        ZD_SUBDOMAIN, ZD_OAUTH_CLIENT_ID, ZD_OAUTH_REDIRECT_URI, ZD_OAUTH_SCOPE
        Optionally: ZD_OAUTH_TOKEN_STORE (defaults to ~/.config/zendesk-mcp/oauth_token.json)
        Credentials are obtained by running `python oauth_authorize.py` once and are
        then stored in the Credential_Store for subsequent process lifecycles.

    Optional env vars (with defaults):
        LOG_LEVEL           - Logging verbosity (default: INFO)
        TOOLS_MAX_PER_PAGE  - Maximum results per page for paginated tools (default: 100)
        TOOLS_MAX_PAGES     - Maximum page number allowed in pagination (default: 100)
        MASK_ERRORS         - If true, hide internal error details from clients (default: true)
    """

    model_config = SettingsConfigDict(env_file='.env', env_file_encoding='utf-8', extra='ignore')

    # --- Required ---
    zd_subdomain: str

    # --- API Token auth (Mode 1) ---
    zd_email: str = ""
    zd_api_token: str = ""

    # --- OAuth PKCE public-client auth (Mode 2) ---
    zd_oauth_client_id: str = ""
    zd_oauth_redirect_uri: str = ""
    zd_oauth_scope: str = ""
    zd_oauth_token_store: str = "~/.config/zendesk-mcp/oauth_token.json"

    # --- Optional operational settings ---
    log_level: str = "INFO"
    tools_max_per_page: int = 100
    tools_max_pages: int = 100
    mask_errors: bool = True

    @property
    def zendesk_base_url(self) -> str:
        """Construct the full Zendesk API base URL from the subdomain."""
        return f"https://{self.zd_subdomain}.zendesk.com"

    @property
    def has_api_token_auth(self) -> bool:
        """True when a non-empty Zendesk email address and API token are both configured."""
        return bool(self.zd_email and self.zd_api_token)

    @property
    def has_public_client_auth(self) -> bool:
        """True when a non-empty Client_Identifier, Configured_Redirect_URI, and Requested_Scope are all configured."""
        return bool(self.zd_oauth_client_id and self.zd_oauth_redirect_uri and self.zd_oauth_scope)

    def resolve_auth_mode(self) -> AuthMode:
        """
        Resolve which authentication mode is configured.

        Raises:
            AuthModeConflict: both API-token and public-client configuration are complete.
            AuthNotConfigured: neither API-token nor public-client configuration is complete.
        """
        if self.has_api_token_auth and self.has_public_client_auth:
            raise AuthModeConflict(
                "Both API-token (ZD_EMAIL + ZD_API_TOKEN) and OAuth PKCE "
                "(ZD_OAUTH_CLIENT_ID + ZD_OAUTH_REDIRECT_URI + ZD_OAUTH_SCOPE) "
                "configuration are complete. Configure exactly one authentication mode."
            )
        if self.has_api_token_auth:
            return AuthMode.API_TOKEN
        if self.has_public_client_auth:
            return AuthMode.OAUTH_PKCE
        raise AuthNotConfigured(
            "No valid auth configured. Set either ZD_EMAIL + ZD_API_TOKEN "
            "or ZD_OAUTH_CLIENT_ID + ZD_OAUTH_REDIRECT_URI + ZD_OAUTH_SCOPE in your .env file."
        )


# Singleton settings instance used throughout the application
settings = Settings()
